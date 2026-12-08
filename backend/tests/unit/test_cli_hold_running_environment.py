"""
Unit tests: ``CLIService.hold_running_environment`` against suspends.

The real hold/claim registry and the real wait loop; the row is a plain object,
the wake is a stand-in that takes the bring-up lock like the real one. No
database. A request that began before a user's suspend must not undo it; one
that arrives during a suspend (automatic or a user's) waits and then wakes.

Run: docker compose exec -T backend python -m pytest tests/unit/test_cli_hold_running_environment.py -q
"""

import asyncio
import uuid
from types import SimpleNamespace

import pytest

from app.services.cli import cli_service
from app.services.cli.cli_service import CLIService
from app.services.environments import use_holds
from app.services.environments.bring_up_lock import bring_up_lock, run_cancellable


class Rig:
    def __init__(self, status: str):
        self.env_id = uuid.uuid4()
        self.row = SimpleNamespace(id=self.env_id, status=status, status_message="")
        self.agent = SimpleNamespace(id=uuid.uuid4())
        self.wakes = 0

    def environment(self):
        return SimpleNamespace(id=self.env_id, status=self.row.status, status_message="")

    async def wake(self, _environment, _agent) -> None:
        async with bring_up_lock(self.env_id, "wake") as handle:
            if self.row.status == "running":
                return
            self.wakes += 1

            async def up():
                self.row.status = "activating"
                await asyncio.sleep(0.4)
                self.row.status = "running"

            try:
                await run_cancellable(handle, up())
            except BaseException:
                self.row.status = "stopped"
                raise

    async def hold(self):
        return await CLIService.hold_running_environment(
            self.environment(), self.agent, "exec"
        )

    async def suspend(self, *, automatic: bool, started: asyncio.Event, seconds: float):
        with use_holds.claim_suspend(self.env_id, automatic=automatic) as claimed:
            assert claimed
            started.set()
            if automatic:
                await asyncio.sleep(seconds)
                self.row.status = "suspended"
            else:
                async with bring_up_lock(self.env_id, "suspend", "cancel"):
                    self.row.status = "suspended"
                    await asyncio.sleep(seconds)


@pytest.fixture
def make_rig(monkeypatch):
    rigs: list[Rig] = []

    def make(status: str) -> Rig:
        rig = Rig(status)
        rigs.append(rig)
        monkeypatch.setattr(
            CLIService, "_read_environment", staticmethod(lambda _id: rig.environment())
        )
        monkeypatch.setattr(CLIService, "ensure_environment_running", rig.wake)
        return rig

    monkeypatch.setattr(cli_service, "_CLAIM_POLL_SECONDS", 0.02)
    monkeypatch.setattr(cli_service, "_ACTIVATION_POLL_SECONDS", 0.02)
    monkeypatch.setattr(cli_service, "record_use", lambda _hold: None)
    return make


class _Session:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


@pytest.fixture(autouse=True)
def _session_stub(monkeypatch):
    class Db(_Session):
        def get(self, _model, _key):
            return SimpleNamespace(id=_key)

    monkeypatch.setattr(cli_service, "create_session", lambda: Db())


def test_request_that_joined_a_wake_does_not_undo_a_users_suspend(make_rig):
    async def scenario():
        rig = make_rig("suspended")
        results: dict[str, object] = {}

        async def exec_(name: str):
            try:
                results[name] = await rig.hold()
            except Exception as exc:  # noqa: BLE001
                results[name] = exc

        a = asyncio.create_task(exec_("A"))
        await asyncio.sleep(0.1)
        b = asyncio.create_task(exec_("B"))
        await asyncio.sleep(0.1)
        started = asyncio.Event()
        s = asyncio.create_task(rig.suspend(automatic=False, started=started, seconds=0.3))
        await asyncio.gather(a, b, s)
        return rig, results

    rig, results = asyncio.run(scenario())
    assert isinstance(results["A"], Exception)
    assert isinstance(results["B"], RuntimeError)
    assert "suspended" in str(results["B"])
    assert rig.row.status == "suspended"
    assert rig.wakes == 1
    assert not use_holds.is_held(rig.env_id)


@pytest.mark.parametrize("automatic", [True, False])
def test_request_arriving_during_a_suspend_waits_then_wakes(make_rig, automatic):
    async def scenario():
        rig = make_rig("running")
        started = asyncio.Event()
        s = asyncio.create_task(rig.suspend(automatic=automatic, started=started, seconds=0.3))
        await started.wait()
        hold = await rig.hold()
        await s
        return rig, hold

    rig, hold = asyncio.run(scenario())
    try:
        assert rig.row.status == "running"
        assert rig.wakes == 1
        assert use_holds.is_held(rig.env_id, "exec")
        assert not hold.superseded
    finally:
        hold.release()
