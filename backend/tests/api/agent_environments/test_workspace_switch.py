"""
Switching an agent's environment must not lose the workspace.

Real instance folders (temporary), real lock and real file copy; only the
container is faked. The clicks go through the API. Two switches overlap by running
the second one's background task inside the first one's.
"""

import asyncio
import shutil
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.models import Agent, AgentEnvironment, Session as ChatSession
from app.services.bundles.install_service import InstallService
from app.services.environments import (
    bring_up_lock,
    workspace_classification,
    workspace_switch,
)
from app.services.environments.bring_up_lock import BringUpCancelled, EnvironmentBusy
from app.services.environments.environment_service import EnvironmentService
from app.services.sessions.session_service import SessionService
from tests.utils import background_tasks
from tests.utils.agent import create_agent_via_api, get_agent
from tests.utils.background_tasks import drain_tasks
from tests.utils.environment import (
    activate_environment,
    create_environment,
    get_environment,
    list_environments,
    set_environment_status,
)

FOLDERS = ("docs", "files", "scripts")


class Switching:
    """An agent with two environments, A (in use) and B, and their files."""

    def __init__(self, client: TestClient, headers: dict, lm, db: Session) -> None:
        self.client, self.headers, self.lm, self.db = client, headers, lm, db
        self.agent_id = create_agent_via_api(client, headers)["id"]
        drain_tasks()
        self.a = list_environments(client, headers, self.agent_id)["data"][0]["id"]
        self.b = self.add_environment()
        self.write(self.a, "from A")

    def add_environment(self) -> str:
        env_id = create_environment(self.client, self.headers, self.agent_id)["id"]
        drain_tasks()
        self.write(env_id, "old")
        return env_id

    def workspace(self, env_id: str) -> Path:
        return self.lm.instances_dir / env_id / "app/workspace"

    def write(self, env_id: str, text: str) -> None:
        for folder in FOLDERS:
            path = self.workspace(env_id) / folder / "work.txt"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def read(self, env_id: str) -> set[str | None]:
        paths = [self.workspace(env_id) / folder / "work.txt" for folder in FOLDERS]
        return {path.read_text() if path.exists() else None for path in paths}

    def click(self, env_id: str) -> None:
        activate_environment(self.client, self.headers, self.agent_id, env_id)

    def wake(self, env_id: str) -> None:
        """What the webapp and the Agent API do with a suspended environment."""
        asyncio.run(
            EnvironmentService.activate_environment(
                self.db, uuid.UUID(self.agent_id), uuid.UUID(env_id)
            )
        )
        drain_tasks()

    def point_at(self, env_id: str) -> None:
        """Rows as a failed switch used to leave them: only the pointer moved."""
        agent = self.db.get(Agent, uuid.UUID(self.agent_id))
        agent.active_environment_id = uuid.UUID(env_id)
        self.db.add(agent)
        self.db.commit()

    @property
    def current(self) -> str:
        """Where messages go."""
        return get_agent(self.client, self.headers, self.agent_id)["active_environment_id"]

    @property
    def holders(self) -> set[str]:
        envs = list_environments(self.client, self.headers, self.agent_id)["data"]
        return {env["id"] for env in envs if env["is_active"]}

    def status(self, env_id: str) -> str:
        return get_environment(self.client, self.headers, env_id)["status"]


    def agent(self) -> Agent:
        return self.db.get(Agent, uuid.UUID(self.agent_id))

    def env(self, env_id: str) -> AgentEnvironment:
        return self.db.get(AgentEnvironment, uuid.UUID(env_id))

    def post(self, env_id: str, operation: str) -> int:
        url = f"/api/v1/environments/{env_id}/{operation}"
        return self.client.post(url, headers=self.headers).status_code

    def delete(self, env_id: str) -> int:
        url = f"/api/v1/environments/{env_id}"
        return self.client.delete(url, headers=self.headers).status_code

    async def message(self, env_id: str) -> set[str | None]:
        """Bring the environment up as a message does; the files it then meets."""
        await self.lm.start_environment(
            self.db, self.env(env_id), self.agent(), reuse_if_running=True
        )
        return self.read(env_id)

    def switch_to_b(self, meanwhile) -> None:
        """Click B and run ``meanwhile`` as a task of its own while A is stopping."""
        tasks: list[asyncio.Task] = []

        async def stop() -> bool:
            if not tasks:
                tasks.append(asyncio.create_task(meanwhile()))
                await asyncio.sleep(0.1)
            return True

        async def run() -> None:
            async with asyncio.timeout(10):
                await asyncio.gather(_next_task(), return_exceptions=True)
                await asyncio.gather(*tasks)

        self.click(self.b)
        with patch.object(self.lm._test_adapter, "stop", stop):
            asyncio.run(run())
        assert tasks

    def kill_backend(self) -> None:
        """The switch task is gone, and so is everything kept in memory."""
        _next_task().close()
        workspace_switch._latest.clear()

    def restart_backend(self) -> None:
        workspace_switch.recover_interrupted_switches()


@pytest.fixture(autouse=True)
def _every_switch_ends():
    with patch.object(bring_up_lock, "_POLL_INTERVAL_SECONDS", 0.01):
        yield
    leftovers = dict(workspace_switch._latest)
    workspace_switch._latest.clear()
    assert not leftovers
    assert not bring_up_lock._held
    assert not bring_up_lock._waiting
    assert not bring_up_lock._reserved


@pytest.fixture
def switching(client, superuser_token_headers, patch_environment_adapter, db) -> Switching:
    return Switching(client, superuser_token_headers, patch_environment_adapter, db)


def _next_task():
    return background_tasks._collector.pending.pop()[0]


@pytest.mark.parametrize("during", ["stop", "copy"])
def test_switching_back_during_a_switch_keeps_the_workspace(
    switching: Switching, during: str
) -> None:
    """The copies would run at the same time and each delete what the other reads."""
    s = switching
    second: list[asyncio.Task] = []
    real_copy = s.lm.copy_workspace_between_environments
    real_copytree = workspace_classification.safe_copytree

    def switch_back(moment: str) -> None:
        if moment == during and not second:
            s.click(s.a)
            second.append(asyncio.create_task(_next_task()))

    async def stop() -> bool:
        switch_back("stop")
        await asyncio.sleep(0.05)
        return True

    async def copy(source, target) -> bool:
        # In a real thread; the API tests otherwise run to_thread inline.
        pair = [SimpleNamespace(id=env.id) for env in (source, target)]
        switch_back("copy")
        return await asyncio.get_running_loop().run_in_executor(
            None, lambda: asyncio.run(real_copy(*pair))
        )

    def slow_copytree(src, dst) -> None:
        time.sleep(0.3)
        real_copytree(src, dst)

    async def both() -> None:
        await _next_task()
        await asyncio.gather(*second)

    s.click(s.b)
    with (
        patch.object(bring_up_lock, "_POLL_INTERVAL_SECONDS", 0.01),
        patch.object(s.lm._test_adapter, "stop", stop),
        patch.object(s.lm, "copy_workspace_between_environments", copy),
        patch.object(workspace_classification, "safe_copytree", slow_copytree),
    ):
        asyncio.run(both())

    assert second
    assert s.read(s.a) == {"from A"}
    assert (s.current, s.holders) == (s.a, {s.a})
    assert (s.status(s.a), s.status(s.b)) == ("running", "stopped")

    # The next switch works as usual.
    drain_tasks()
    s.click(s.b)
    drain_tasks()
    assert s.read(s.b) == {"from A"}
    assert (s.current, s.holders) == (s.b, {s.b})


def test_switch_interrupted_before_the_copy(switching: Switching) -> None:
    """
    1. A reload cancels the switch while A is being stopped: A is in use again
    2. Activating A brings it up with its workspace
    """
    s = switching

    async def interrupted() -> None:
        task = asyncio.create_task(_next_task())

        async def stop() -> bool:
            task.cancel()
            return True

        with patch.object(s.lm._test_adapter, "stop", stop):
            with pytest.raises(asyncio.CancelledError):
                await task

    s.click(s.b)
    asyncio.run(interrupted())
    assert (s.current, s.holders) == (s.a, {s.a})

    s.click(s.a)
    drain_tasks()
    assert s.read(s.a) == {"from A"}
    assert (s.current, s.holders, s.status(s.a)) == (s.a, {s.a}, "running")


@pytest.mark.parametrize("stopped_meanwhile", [False, True])
def test_partly_failed_copy_fails_the_switch(
    switching: Switching, stopped_meanwhile: bool
) -> None:
    """
    1. One folder cannot be copied: B is in error and not started, A stays in
       use, and messages that waited for B go to A
    2. Also when a stop of B has already cancelled the start
    3. Repeated, the switch works
    """
    s = switching
    real_copytree = workspace_classification.safe_copytree

    def failing_copytree(src, dst) -> None:
        if src.name == "files":
            raise OSError("no space left")
        real_copytree(src, dst)

    user_stops = [s.b] if stopped_meanwhile else []

    async def stop() -> bool:
        if user_stops:
            user_stops.clear()
            r = s.client.post(f"/api/v1/environments/{s.b}/stop", headers=s.headers)
            assert r.status_code == 200, r.text
        return True

    start = AsyncMock()
    s.click(s.b)
    with (
        patch.object(workspace_classification, "safe_copytree", failing_copytree),
        patch.object(s.lm._test_adapter, "stop", stop),
        patch.object(s.lm._test_adapter, "start", start),
        patch.object(SessionService, "resume_parked_sessions") as resume,
    ):
        drain_tasks()

    start.assert_not_awaited()
    assert str(resume.call_args.args[1]) == s.b
    b = get_environment(s.client, s.headers, s.b)
    assert b["status"] == "error"
    assert "Could not copy the workspace" in b["status_message"]
    assert "no space left" in b["status_message"]
    assert (s.current, s.holders, s.status(s.a)) == (s.a, {s.a}, "stopped")
    assert s.read(s.a) == {"from A"}

    s.click(s.b)
    drain_tasks()
    assert s.read(s.b) == {"from A"}
    assert (s.current, s.holders, s.status(s.b)) == (s.b, {s.b}, "running")


def test_source_without_an_instance_folder_is_nothing_to_copy(switching: Switching) -> None:
    s = switching
    shutil.rmtree(s.lm.instances_dir / s.a)
    s.click(s.b)
    drain_tasks()
    assert s.read(s.b) == {"old"}
    assert (s.current, s.holders, s.status(s.b)) == (s.b, {s.b}, "running")


def test_webapp_wake_after_a_failed_switch(switching: Switching) -> None:
    """It copies nothing over the environment in use and leaves the other alone."""
    s = switching
    s.point_at(s.b)
    s.write(s.b, "newer work in B")
    set_environment_status(s.db, s.b, "suspended")

    s.wake(s.b)

    assert s.read(s.b) == {"newer work in B"}
    assert s.read(s.a) == {"from A"}
    assert s.a in s.holders
    assert s.current == s.b
    assert (s.status(s.a), s.status(s.b)) == ("running", "running")


def test_rows_that_disagree_are_never_copied_over_each_other(switching: Switching) -> None:
    """
    1. Messages go to B, the flag is on A: switching either way copies nothing
    2. A third environment takes over the one used last; the other keeps its work
    """
    s = switching
    s.point_at(s.b)
    s.write(s.b, "from B")

    for env_id in (s.a, s.b, s.a, s.b):
        s.click(env_id)
        drain_tasks()
        assert (s.read(s.a), s.read(s.b)) == ({"from A"}, {"from B"})
        assert (s.current, s.status(env_id)) == (env_id, "running")
        assert s.holders == {s.a, s.b}

    c = s.add_environment()
    s.click(c)
    drain_tasks()
    assert s.read(c) == {"from B"}
    assert s.holders == {s.a, c}


def test_rows_without_a_flag(switching: Switching) -> None:
    """The environment messages go to is the source."""
    s = switching
    a = s.db.get(AgentEnvironment, uuid.UUID(s.a))
    a.is_active = False
    s.db.add(a)
    s.db.commit()

    s.click(s.b)
    drain_tasks()
    assert s.read(s.b) == {"from A"}
    assert (s.current, s.holders) == (s.b, {s.b})


@pytest.mark.parametrize("clicked", ["a", "b"])
def test_backend_killed_before_the_copy(switching: Switching, clicked: str) -> None:
    """
    1. The next start of the backend points the agent back to A
    2. Activating either one works, and so do the switches after it
    """
    s = switching
    s.click(s.b)
    s.kill_backend()
    assert (s.current, s.holders) == (s.b, {s.a})

    s.restart_backend()
    assert (s.current, s.holders) == (s.a, {s.a})

    target = getattr(s, clicked)
    s.click(target)
    drain_tasks()
    assert s.read(target) == {"from A"}
    assert (s.current, s.holders) == (target, {target})

    s.click(s.a)
    drain_tasks()
    s.write(s.a, "later A")
    s.click(s.b)
    drain_tasks()
    assert s.read(s.b) == {"later A"}
    assert s.holders == {s.b}


def test_startup_recovery_leaves_other_agents_alone(switching: Switching) -> None:
    """
    1. Finished switch, also with a leftover marker: nothing changes
    2. Rows that disagree without a marker: B may hold work, nothing changes
    3. The same after a killed switch whose target was started without recovery
    4. A failing database does not fail the startup
    """
    s = switching
    s.click(s.b)
    drain_tasks()
    b = s.env(s.b)
    assert workspace_switch.PENDING_KEY not in b.config
    workspace_switch.set_pending(b, True)
    s.db.add(b)
    s.db.commit()
    s.restart_backend()
    assert (s.current, s.holders) == (s.b, {s.b})

    s.click(s.a)
    drain_tasks()
    b = s.env(s.b)
    workspace_switch.set_pending(b, False)
    s.db.add(b)
    s.point_at(s.b)
    s.restart_backend()
    assert (s.current, s.holders) == (s.b, {s.a})

    s.point_at(s.a)
    s.click(s.b)
    s.kill_backend()
    asyncio.run(s.message(s.b))
    s.restart_backend()
    assert s.current == s.b

    with patch.object(workspace_switch, "create_session", side_effect=OSError("db")):
        workspace_switch.recover_interrupted_switches()


def test_message_after_a_stop_waits_for_the_copy(switching: Switching) -> None:
    """While A is stopping: Stop B, a message works in B, Stop B again."""
    s = switching
    met = []

    async def meanwhile() -> None:
        assert s.post(s.b, "stop") == 200
        met.append(await s.message(s.b))
        s.write(s.b, "new work in B")
        assert s.post(s.b, "stop") == 200

    s.switch_to_b(meanwhile)
    assert met == [{"from A"}]
    assert s.read(s.b) == {"new work in B"}
    assert (s.current, s.holders, s.status(s.b)) == (s.b, {s.b}, "stopped")


@pytest.mark.parametrize("operation", ["rebuild", "restart"])
def test_rebuild_of_the_target_is_refused_until_the_copy(
    switching: Switching, operation: str
) -> None:
    """It would cancel the switch's start, and a message would win the next turn."""
    s = switching
    met = []

    async def meanwhile() -> None:
        message = asyncio.create_task(s.message(s.b))
        await asyncio.sleep(0)
        assert s.post(s.b, operation) == 409
        met.append(await message)

    s.switch_to_b(meanwhile)
    assert met == [{"from A"}]
    assert (s.current, s.holders, s.status(s.b)) == (s.b, {s.b}, "running")
    assert s.post(s.b, operation) == 200


def test_update_of_the_target_waits_for_the_copy(switching: Switching) -> None:
    """A bundle update or git pull; an automatic one is skipped."""
    s = switching

    async def meanwhile() -> None:
        with pytest.raises(EnvironmentBusy):
            async with InstallService.exclusive_active_environment(
                s.db, s.agent(), "skip"
            ):
                pass
        async with InstallService.exclusive_active_environment(s.db, s.agent()) as env:
            assert (str(env.id), s.read(s.b)) == (s.b, {"from A"})
            s.write(s.b, "new revision")

    s.switch_to_b(meanwhile)
    assert s.read(s.b) == {"new revision"}
    assert s.holders == {s.b}


def test_target_that_was_starting_at_the_click(switching: Switching) -> None:
    """Its start ends during the switch, but messages are not let in on old files."""
    s = switching
    switches = []
    seen = []

    async def start() -> bool:
        if not switches:
            s.click(s.b)
            switches.append(_next_task())
        return True

    async def run() -> None:
        await s.message(s.b)
        seen.append(s.status(s.b))
        await switches[0]

    with patch.object(s.lm._test_adapter, "start", start):
        asyncio.run(run())
    assert seen == ["starting"]
    assert s.read(s.b) == {"from A"}
    assert (s.current, s.holders, s.status(s.b)) == (s.b, {s.b}, "running")


@pytest.mark.parametrize("end", ["failed", "replaced", "cancelled"])
def test_switch_that_ends_without_the_copy_lets_the_target_go(
    switching: Switching, end: str
) -> None:
    """
    1. A start that waited for it is off, and its messages go to A
    2. B can be started and switched to again
    """
    s = switching
    real_copy = s.lm.copy_workspace_between_environments

    async def copy(source, target) -> bool:
        if end == "failed":
            raise OSError("no space left")
        if end == "cancelled":
            raise asyncio.CancelledError
        return await real_copy(source, target)

    async def meanwhile() -> None:
        message = asyncio.create_task(s.message(s.b))
        await asyncio.sleep(0.02)
        second = None
        if end == "replaced":
            s.click(s.a)
            second = asyncio.create_task(_next_task())
        with pytest.raises(BringUpCancelled, match="by a switch"):
            await message
        if second:
            await second

    with (
        patch.object(s.lm, "copy_workspace_between_environments", copy),
        patch.object(SessionService, "resume_parked_sessions") as resume,
    ):
        s.switch_to_b(meanwhile)
    assert s.b in {str(call.args[1]) for call in resume.call_args_list}
    assert (s.current, s.holders) == (s.a, {s.a})
    assert s.read(s.a) == {"from A"}

    assert s.post(s.b, "start") == 200
    s.click(s.b)
    drain_tasks()
    assert s.read(s.b) == {"from A"}
    assert (s.current, s.holders, s.status(s.b)) == (s.b, {s.b}, "running")


@pytest.mark.parametrize("during", ["stop", "copy"])
def test_source_cannot_be_deleted_before_the_copy(
    switching: Switching, during: str
) -> None:
    s = switching
    real_copytree = workspace_classification.safe_copytree
    answers = []

    def delete_a(moment: str) -> None:
        if moment == during and not answers:
            answers.append(s.delete(s.a))

    def copytree(src, dst) -> None:
        if src.name == "files":
            delete_a("copy")
        real_copytree(src, dst)

    async def meanwhile() -> None:
        delete_a("stop")

    with patch.object(workspace_classification, "safe_copytree", copytree):
        s.switch_to_b(meanwhile)
    assert answers == [409]
    assert s.read(s.b) == {"from A"}
    assert (s.current, s.holders, s.status(s.b)) == (s.b, {s.b}, "running")
    assert s.delete(s.a) == 200


def test_switch_waits_for_an_environment_being_created(switching: Switching) -> None:
    """
    1. A is the agent's environment and still being built, as after an install
    2. Activating B waits for A's content and takes it over; A is not started
    """
    s = switching
    s.agent_id = create_agent_via_api(s.client, s.headers)["id"]
    s.a = list_environments(s.client, s.headers, s.agent_id)["data"][0]["id"]
    build = _next_task()
    s.point_at(s.a)
    s.b = s.add_environment()
    real_create = s.lm.create_environment_instance

    async def create(session, environment, *args, **kwargs):
        await asyncio.sleep(0.1)
        await real_create(session, environment, *args, **kwargs)
        s.write(str(environment.id), "bundle content")

    async def run() -> None:
        building = asyncio.create_task(build)
        await asyncio.sleep(0.01)
        s.click(s.b)
        await _next_task()
        await building

    with patch.object(s.lm, "create_environment_instance", create):
        asyncio.run(run())
    assert s.read(s.b) == {"bundle content"}
    assert (s.current, s.holders) == (s.b, {s.b})
    assert (s.status(s.a), s.status(s.b)) == ("stopped", "running")


def test_switch_does_not_wait_for_an_unrelated_creation(switching: Switching) -> None:
    s = switching
    create_environment(s.client, s.headers, s.agent_id)
    build = _next_task()
    real_create = s.lm.create_environment_instance

    async def run() -> None:
        creating, switched = asyncio.Event(), asyncio.Event()

        async def create(session, environment, *args, **kwargs):
            creating.set()
            await switched.wait()
            await real_create(session, environment, *args, **kwargs)

        with patch.object(s.lm, "create_environment_instance", create):
            building = asyncio.create_task(build)
            try:
                await creating.wait()
                s.click(s.b)
                async with asyncio.timeout(5):
                    await _next_task()
                assert s.status(s.b) == "running"
                assert not building.done()
            finally:
                switched.set()
                await building

    asyncio.run(run())
    assert s.read(s.b) == {"from A"}
    assert (s.current, s.holders) == (s.b, {s.b})


@pytest.mark.parametrize("a_was", ["used", "never used", "only in a session"])
def test_no_environment_in_use_and_no_flag(switching: Switching, a_was: str) -> None:
    """
    1. Old rows: messages go to B, nothing is flagged. B is deleted, C is added
    2. Activating C takes over A, the one used last
    3. Never used: A all the same; in ``error`` only if it had a session
    4. Activating A again keeps the work
    """
    s = switching
    a = s.env(s.a)
    a.is_active = False
    a.status = "error" if a_was == "only in a session" else "stopped"
    if a_was != "used":
        a.last_activity_at = None
    s.db.add(a)
    if a_was == "only in a session":
        s.db.add(ChatSession(environment_id=a.id, user_id=s.agent().owner_id))
    s.db.commit()
    s.point_at(s.b)
    assert s.delete(s.b) == 200
    c = s.add_environment()
    assert (s.current, s.holders) == (None, set())

    for env_id in (c, s.a):
        s.click(env_id)
        drain_tasks()
        assert s.read(env_id) == {"from A"}
        assert (s.current, s.holders) == (env_id, {env_id})


def test_no_flag_and_the_one_used_last_is_activated(switching: Switching) -> None:
    """It keeps its files, whatever the others hold."""
    s = switching
    s.click(s.b)
    drain_tasks()
    s.write(s.b, "newer work in B")
    b, agent = s.env(s.b), s.agent()
    b.is_active = False
    agent.active_environment_id = None
    s.db.add(b)
    s.db.add(agent)
    s.db.commit()

    s.click(s.b)
    drain_tasks()
    assert s.read(s.b) == {"newer work in B"}
    assert (s.current, s.holders) == (s.b, {s.b})


def test_refused_delete_says_what_to_do(switching: Switching) -> None:
    """A switch is running, or the rows disagree without one."""
    s = switching

    def refusal() -> str:
        r = s.client.delete(f"/api/v1/environments/{s.a}", headers=s.headers)
        assert r.status_code == 409, r.text
        return r.json()["detail"]

    s.click(s.b)
    assert "Try again when the switch is done" in refusal()
    drain_tasks()

    s.click(s.a)
    drain_tasks()
    s.point_at(s.b)
    assert "Activate an environment first" in refusal()
