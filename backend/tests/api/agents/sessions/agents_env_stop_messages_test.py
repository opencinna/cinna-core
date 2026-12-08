"""Messages and the environment they need: a user's Stop during a bring-up, and
the idle clock.

The bring-up is the real one (only the adapter is a stub), cancelled in its
container start. The lock's own rules are covered in
``tests/unit/test_env_bring_up_lock.py``.

``EnvironmentService`` is called directly for the Stop: it has to run on the
event loop of the bring-up it cancels, which a ``TestClient`` request cannot.
"""
import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.models import AgentEnvironment
from app.services.environments.environment_service import EnvironmentService
from tests.stubs.agent_env_stub import StubAgentEnvConnector
from tests.stubs.environment_adapter_stub import EnvironmentTestAdapter
from tests.utils.agent import create_agent_via_api, get_agent
from tests.utils.background_tasks import drain_tasks
from tests.utils.environment import get_environment, stop_environment
from tests.utils.message import get_messages_by_role, send_message
from tests.utils.session import create_session_via_api, get_session


@pytest.mark.parametrize("late_message", [None, "other_session", "same_session"])
def test_stop_during_a_start_and_the_messages_around_it(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
    db: Session,
    late_message: str | None,
) -> None:
    """
    1. A message starts the stopped environment; the user stops it during that
       start. Nothing else: it stays stopped, the message stays pending.
    2. A message sent while the Stop still cancels the start brings the
       environment up again after the Stop, in whichever session it was sent.
    """
    headers = superuser_token_headers
    lm = patch_environment_adapter
    adapter = EnvironmentTestAdapter()
    lm.get_adapter = lambda _env: adapter
    agent = create_agent_via_api(client, headers)
    drain_tasks()
    env_id = get_agent(client, headers, agent["id"])["active_environment_id"]
    early, other = (
        create_session_via_api(client, headers, agent["id"])["id"] for _ in range(2)
    )
    late = {"other_session": other, "same_session": early}.get(late_message)
    stop_environment(client, headers, env_id)
    send_message(client, headers, early, "before the stop")

    real_adapter_start, real_start = adapter.start, lm.start_environment
    stops: list[asyncio.Task] = []

    async def adapter_start() -> bool:
        if stops:
            return await real_adapter_start()
        stops.append(
            asyncio.create_task(EnvironmentService.stop_environment(db, UUID(env_id)))
        )
        try:
            await asyncio.wait_for(asyncio.Event().wait(), 10)
        except asyncio.CancelledError:
            assert get_environment(client, headers, env_id)["status"] == "starting"
            if late:
                send_message(client, headers, late, "during the stop")
            raise

    async def start_environment(*args, **kwargs) -> bool:
        try:
            return await real_start(*args, **kwargs)
        finally:
            if not stops[0].done():
                await stops[0]  # before its event loop is closed

    with (
        patch.object(adapter, "start", adapter_start),
        patch.object(lm, "start_environment", start_environment),
        patch(
            "app.services.sessions.message_service.agent_env_connector",
            StubAgentEnvConnector(response_text="here"),
        ),
    ):
        drain_tasks()

    assert len(stops) == 1 and stops[0].exception() is None
    status = get_environment(client, headers, env_id)["status"]
    assert status == ("running" if late else "stopped")

    def delivered(session_id: str) -> list[str]:
        messages = get_messages_by_role(client, headers, session_id, "user")
        return [m["sent_to_agent_status"] for m in messages]

    assert delivered(early) == {
        None: ["pending"],
        "other_session": ["pending"],
        "same_session": ["sent", "sent"],
    }[late_message]
    assert delivered(other) == (["sent"] if late_message == "other_session" else [])
    for session_id in (early, other):
        assert get_session(client, headers, session_id)["interaction_status"] == ""


def test_message_to_a_running_environment_counts_as_activity(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """Before the stream shows on the session row, only this stops the idle suspend."""
    headers = superuser_token_headers
    agent = create_agent_via_api(client, headers)
    drain_tasks()
    env_id = UUID(get_agent(client, headers, agent["id"])["active_environment_id"])
    session = create_session_via_api(client, headers, agent["id"])
    env = db.get(AgentEnvironment, env_id)
    env.last_activity_at = datetime.now(UTC) - timedelta(hours=1)
    db.add(env)
    db.commit()

    send_message(client, headers, session["id"], "hello")

    db.refresh(env)
    idle = datetime.now(UTC).replace(tzinfo=None) - env.last_activity_at.replace(tzinfo=None)
    assert idle < timedelta(minutes=2)
