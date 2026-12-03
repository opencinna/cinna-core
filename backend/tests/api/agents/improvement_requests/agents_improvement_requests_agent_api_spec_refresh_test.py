"""
Completing an ``agent_api``-kind improvement request re-harvests the producer
spec in the background.

The capability-request contract tells consumers to re-read the spec once a
request is ``completed``, so ``update_status`` schedules
``AgentApiService.refresh_spec_cache(<producer active env id>)``. It does so
only for agent_api-kind requests moving to ``completed``, and a failure to
schedule never fails the status update.
"""
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.core.config import settings
from tests.utils.agent_api_keys import setup_producer
from tests.utils.agent_api_requests import connected_consumer, file_request
from tests.utils.background_tasks import drain_tasks
from tests.utils.session import create_session_via_api

API = settings.API_V1_STR
REFRESH = "app.services.agent_api.agent_api_service.AgentApiService.refresh_spec_cache"
SCHEDULER = "app.utils.create_task_with_error_logging"


class _Spy:
    """Records refresh_spec_cache calls and the scheduled task names."""

    def __init__(self):
        self.refresh_calls: list = []
        self.task_names: list = []

    async def refresh(self, env_id):
        self.refresh_calls.append(env_id)

    def refresh_factory(self, env_id):
        self.refresh_calls.append(env_id)
        return self._noop()

    @staticmethod
    async def _noop():
        return None

    def schedule(self, coro, task_name="background_task", on_drop=None):
        self.task_names.append(task_name)
        coro.close()


def _patch(spy):
    return (
        patch(REFRESH, new_callable=MagicMock, side_effect=spy.refresh_factory),
        patch(SCHEDULER, side_effect=spy.schedule),
    )


def _set_status(client, h, request_id, status):
    return client.patch(
        f"{API}/improvement-requests/{request_id}", headers=h,
        json={"status": status, "resolution_note": f"now {status}"},
    )


def _capability_request(client, h, name):
    producer = setup_producer(client, h, name=name)
    consumer = connected_consumer(client, h, producer["id"])
    return producer, file_request(client, producer["id"], consumer["headers"])


def test_completing_agent_api_request_schedules_spec_refresh_for_active_env(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    h = superuser_token_headers
    producer, cap = _capability_request(client, h, "Refresh On Complete Producer")
    fetched = client.get(f"{API}/agents/{producer['id']}", headers=h)
    assert fetched.status_code == 200, fetched.text
    env_id = fetched.json()["active_environment_id"]
    assert env_id is not None

    spy = _Spy()
    p_refresh, p_sched = _patch(spy)
    with p_refresh as refresh_mock, p_sched:
        r = _set_status(client, h, cap["id"], "completed")

    assert r.status_code == 200, r.text
    assert r.json()["status"] == "completed"
    assert [str(c) for c in spy.refresh_calls] == [env_id]
    refresh_mock.assert_called_once()
    assert spy.task_names == [f"agent_api_spec_refresh_{cap['id']}"]


def test_non_completed_statuses_do_not_schedule_spec_refresh(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    h = superuser_token_headers
    _, cap = _capability_request(client, h, "No Refresh Other Status Producer")

    spy = _Spy()
    p_refresh, p_sched = _patch(spy)
    with p_refresh, p_sched:
        for status in ("in_progress", "declined", "new"):
            r = _set_status(client, h, cap["id"], status)
            assert r.status_code == 200, r.text
            assert r.json()["status"] == status

    assert spy.refresh_calls == []
    assert spy.task_names == []


def test_completing_session_request_does_not_schedule_spec_refresh(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    from tests.stubs.agent_env_stub import StubAgentEnvConnector
    from tests.utils.message import send_message

    h = superuser_token_headers
    pid = setup_producer(client, h, name="Session Kind No Refresh Producer")["id"]
    session = create_session_via_api(client, h, pid)
    drain_tasks()
    stub = StubAgentEnvConnector(response_text="Noted.")
    with patch("app.services.sessions.message_service.agent_env_connector", stub):
        send_message(client, h, session["id"], content="Needs work.")
        drain_tasks()
    created = client.post(
        f"{API}/improvement-requests", headers=h,
        json={"session_id": session["id"], "comment": "Session ask."},
    )
    assert created.status_code == 201, created.text
    assert created.json()["kind"] == "session"

    spy = _Spy()
    p_refresh, p_sched = _patch(spy)
    with p_refresh, p_sched:
        r = _set_status(client, h, created.json()["id"], "completed")

    assert r.status_code == 200, r.text
    assert r.json()["status"] == "completed"
    assert spy.refresh_calls == []
    assert spy.task_names == []


def test_failing_refresh_scheduling_does_not_fail_status_update(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    h = superuser_token_headers
    _, cap = _capability_request(client, h, "Raising Refresh Producer")

    with patch(REFRESH, new_callable=MagicMock, side_effect=RuntimeError("env unreachable")):
        r = _set_status(client, h, cap["id"], "completed")

    assert r.status_code == 200, r.text
    assert r.json()["status"] == "completed"
    assert r.json()["resolution_note"] == "now completed"


def test_failing_scheduler_does_not_fail_status_update(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    h = superuser_token_headers
    _, cap = _capability_request(client, h, "Raising Scheduler Producer")

    spy = _Spy()
    with patch(REFRESH, new_callable=MagicMock, side_effect=spy.refresh_factory), patch(
        SCHEDULER, side_effect=RuntimeError("no loop")
    ):
        r = _set_status(client, h, cap["id"], "completed")

    assert r.status_code == 200, r.text
    assert r.json()["status"] == "completed"
    # Persisted despite the scheduling failure.
    mine = client.get(f"{API}/improvement-requests/mine", headers=h).json()["data"]
    assert {x["id"]: x["status"] for x in mine}[cap["id"]] == "completed"
