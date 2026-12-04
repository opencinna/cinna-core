"""
Env audit log: audited reads (plan §5, §10.4).

Coverage (API-only):

  1. Logs snapshot (``GET /environments/{id}/logs``) → one-shot ``read`` row
     ``logs_snapshot`` with ``meta.lines``; noise, so the default admin list
     hides it and ``include_noise=true`` shows it.
  2. Terminal session → ``read`` row ``terminal_session`` opened
     ``in_progress`` and closed with ``meta.exit_reason`` + ``meta.source_ip``:
     a normal close (``client_disconnect``, ``success``) and an unreachable
     env-core (``env_unreachable``, ``error`` — errors are never noise).
  3. Logs follow → ``read`` row ``logs_follow``, closed on teardown.
  4. CLI exec → ``read`` row ``cli_exec`` (actor ``cli``, trigger
     ``cli_exec``) closed with ``meta.exit_code`` / ``meta.final_event`` and a
     redacted ``meta.command``.

Notes:
  The console WS auth/role/status gates are covered in ``test_env_console.py``;
  these tests only open sockets that pass them. env-core is replaced by
  patching ``agent_env_connector`` (``open_shell_websocket`` /
  ``stream_command``), as there.
"""
import asyncio
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.core.config import settings
from app.services.environments.env_console_activity_tracker import (
    env_console_activity_tracker,
)
from tests.utils.agent import create_agent_via_api
from tests.utils.background_tasks import drain_tasks
from tests.utils.cli import cli_auth_headers, create_setup_token, exchange_setup_token
from tests.utils.env_audit import get_env_action_logs, list_admin_action_logs, rows_of
from tests.utils.environment import list_environments

_API = settings.API_V1_STR
_CONSOLE = f"{_API}/env-console"
_CONNECTOR = "app.services.environments.agent_env_connector.agent_env_connector"


def _agent_with_env(client: TestClient, headers: dict[str, str]) -> tuple[dict, str]:
    agent = create_agent_via_api(client, headers)
    drain_tasks()
    env = list_environments(client, headers, agent["id"])["data"][0]
    assert env["status"] == "running"
    return agent, env["id"]


def _raw_token(headers: dict[str, str]) -> str:
    return headers["Authorization"].removeprefix("Bearer ")


def _reads(client, headers, env_id: str, action: str) -> list[dict]:
    return rows_of(get_env_action_logs(client, headers, env_id)["data"], kind="read", action=action)


class _ClosedEnvShell:
    """An env-core shell socket that ends at once (the remote shell exited)."""

    def __init__(self) -> None:
        self.closed = False

    async def send(self, data) -> None:
        pass

    async def recv(self):
        raise ConnectionError("shell exited")

    async def close(self) -> None:
        self.closed = True


def _open_ws(client: TestClient, url: str) -> None:
    """Connect and let the server end the session (either side may close)."""
    try:
        with client.websocket_connect(url) as ws:
            try:
                ws.receive_text()
            except WebSocketDisconnect:
                pass
    except WebSocketDisconnect:
        pass


def test_logs_snapshot_is_a_noise_read_row(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    1. GET /environments/{id}/logs?lines=40 → 200.
    2. One ``logs_snapshot`` read: ``success``, ``meta.lines == 40``, actor the
       caller via ``owner_ui``, noise.
    3. Default admin list hides it; ``include_noise=true`` (and ``kind=read``)
       shows it.
    """
    headers = superuser_token_headers
    _, env_id = _agent_with_env(client, headers)

    r = client.get(f"{_API}/environments/{env_id}/logs", headers=headers, params={"lines": 40})
    assert r.status_code == 200, r.text

    reads = _reads(client, headers, env_id, "logs_snapshot")
    assert len(reads) == 1
    row = reads[0]
    assert row["status"] == "success"
    assert row["meta"] == {"lines": 40}
    assert row["trigger"] == "owner_ui"
    assert row["actor_type"] == "user"
    assert row["is_noise"] is True
    assert row["operation_id"] == row["id"]

    default = list_admin_action_logs(client, headers, environment_id=env_id)["data"]
    assert row["id"] not in {r["id"] for r in default}
    noisy = list_admin_action_logs(
        client, headers, environment_id=env_id, include_noise=True, kind=["read"]
    )["data"]
    assert [r["id"] for r in noisy] == [row["id"]]


def test_terminal_session_opens_and_closes_a_read_row(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    1. Terminal against a shell that exits at once → the read row is
       ``success`` with ``exit_reason="client_disconnect"``, ``source_ip``,
       ``finished_at`` / ``duration_ms``; trigger ``console``; noise.
    2. Terminal against an unreachable env-core → a second row, ``error``,
       ``exit_reason="env_unreachable"``, not noise (shown by the default
       admin list).
    """
    headers = superuser_token_headers
    _, env_id = _agent_with_env(client, headers)
    url = f"{_CONSOLE}/{env_id}/terminal?token={_raw_token(headers)}"

    shell = _ClosedEnvShell()
    with patch(f"{_CONNECTOR}.open_shell_websocket", new=AsyncMock(return_value=shell)):
        _open_ws(client, url)

    rows = _reads(client, headers, env_id, "terminal_session")
    assert len(rows) == 1
    ok = rows[0]
    assert ok["status"] == "success"
    assert ok["trigger"] == "console"
    assert ok["actor_type"] == "user"
    assert ok["meta"]["exit_reason"] == "client_disconnect"
    assert "source_ip" in ok["meta"]
    assert ok["finished_at"] is not None
    assert isinstance(ok["duration_ms"], int)
    assert ok["is_noise"] is True

    with patch(
        f"{_CONNECTOR}.open_shell_websocket",
        new=AsyncMock(side_effect=RuntimeError("no env-core in test")),
    ):
        _open_ws(client, url)

    rows = _reads(client, headers, env_id, "terminal_session")
    assert len(rows) == 2
    failed = next(r for r in rows if r["id"] != ok["id"])
    assert failed["status"] == "error"
    assert failed["meta"]["exit_reason"] == "env_unreachable"
    assert failed["summary"] == "Environment shell unreachable"
    assert "source_ip" in failed["meta"]
    assert failed["is_noise"] is False

    default = list_admin_action_logs(client, headers, environment_id=env_id, kind=["read"])
    assert [r["id"] for r in default["data"]] == [failed["id"]]


_PUMP = (
    "app.services.environments.environment_console_service."
    "EnvironmentConsoleService._pump_bidirectional"
)


def _open_ws_swallowing_errors(client: TestClient, url: str) -> None:
    """Connect; the server-side failure may surface as any exception."""
    try:
        with client.websocket_connect(url) as ws:
            ws.receive_text()
    except BaseException:  # noqa: BLE001 - CancelledError is a BaseException
        pass


def _single_terminal_read(client, headers, env_id: str) -> dict:
    rows = _reads(client, headers, env_id, "terminal_session")
    assert len(rows) == 1
    assert rows[0]["status"] != "in_progress"
    assert rows[0]["finished_at"] is not None
    assert env_console_activity_tracker.count_for_env(uuid.UUID(env_id)) == 0
    return rows[0]


def test_terminal_read_row_is_closed_when_the_pump_raises(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """Pump raises: row closed as ``error`` / ``exit_reason=error``, tracker 0."""
    headers = superuser_token_headers
    _, env_id = _agent_with_env(client, headers)
    url = f"{_CONSOLE}/{env_id}/terminal?token={_raw_token(headers)}"

    with (
        patch(f"{_CONNECTOR}.open_shell_websocket", new=AsyncMock(return_value=_ClosedEnvShell())),
        patch(_PUMP, new=AsyncMock(side_effect=RuntimeError("pump exploded"))),
    ):
        _open_ws_swallowing_errors(client, url)

    row = _single_terminal_read(client, headers, env_id)
    assert row["status"] == "error"
    assert row["meta"]["exit_reason"] == "error"


def test_terminal_read_row_is_interrupted_when_the_pump_is_cancelled(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """Pump cancelled: row ``interrupted`` / ``exit_reason=cancelled``, tracker 0."""
    headers = superuser_token_headers
    _, env_id = _agent_with_env(client, headers)
    url = f"{_CONSOLE}/{env_id}/terminal?token={_raw_token(headers)}"

    with (
        patch(f"{_CONNECTOR}.open_shell_websocket", new=AsyncMock(return_value=_ClosedEnvShell())),
        patch(_PUMP, new=AsyncMock(side_effect=asyncio.CancelledError())),
    ):
        _open_ws_swallowing_errors(client, url)

    row = _single_terminal_read(client, headers, env_id)
    assert row["status"] == "interrupted"
    assert row["meta"]["exit_reason"] == "cancelled"


def test_terminal_read_row_is_closed_when_connect_raises_unexpectedly(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """A non-RuntimeError while opening env-core: row ``error``, tracker 0."""
    headers = superuser_token_headers
    _, env_id = _agent_with_env(client, headers)
    url = f"{_CONSOLE}/{env_id}/terminal?token={_raw_token(headers)}"

    with patch(
        f"{_CONNECTOR}.open_shell_websocket",
        new=AsyncMock(side_effect=ValueError("unexpected")),
    ):
        _open_ws_swallowing_errors(client, url)

    row = _single_terminal_read(client, headers, env_id)
    assert row["status"] == "error"
    assert row["meta"]["exit_reason"] == "error"


def test_logs_follow_opens_and_closes_a_read_row(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """Logs follow (the stub has no log stream, so it ends at once) → one
    ``logs_follow`` read, closed (``success``, ``finished_at`` set)."""
    headers = superuser_token_headers
    _, env_id = _agent_with_env(client, headers)

    _open_ws(client, f"{_CONSOLE}/{env_id}/logs/stream?token={_raw_token(headers)}")

    rows = _reads(client, headers, env_id, "logs_follow")
    assert len(rows) == 1
    assert rows[0]["status"] == "success"
    assert rows[0]["finished_at"] is not None
    assert rows[0]["trigger"] == "console"
    assert rows[0]["is_noise"] is True


@pytest.mark.parametrize(
    ("events", "exit_code", "final_event", "status"),
    [
        ([{"type": "stdout", "content": "hi"}, {"type": "done", "exit_code": 3}], 3, "done", "success"),
        ([{"type": "error", "content": "boom"}], None, "error", "error"),
    ],
)
def test_cli_exec_writes_a_closed_read_row(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    events: list[dict],
    exit_code: int | None,
    final_event: str,
    status: str,
) -> None:
    """
    1. A CLI token runs ``POST /cli/agents/{id}/exec`` with a command carrying
       a ``Bearer`` token; env-core streams the given events.
    2. One ``cli_exec`` read: actor ``cli`` / trigger ``cli_exec``, closed with
       the final event's exit code and type; ``meta.command`` is redacted.
    """
    headers = superuser_token_headers
    agent, env_id = _agent_with_env(client, headers)
    cli_jwt = exchange_setup_token(
        client, create_setup_token(client, headers, agent["id"])["token"]
    )["cli_token"]

    async def _stream(**_kwargs):
        for event in events:
            yield event

    command = "curl -H 'Authorization: Bearer abc123secret' http://x"
    with patch(f"{_CONNECTOR}.stream_command", new=_stream):
        r = client.post(
            f"{_API}/cli/agents/{agent['id']}/exec",
            headers=cli_auth_headers(cli_jwt),
            json={"command": command},
        )
    assert r.status_code == 200, r.text
    assert '"exec_id"' in r.text

    rows = _reads(client, headers, env_id, "cli_exec")
    assert len(rows) == 1
    row = rows[0]
    assert row["actor_type"] == "cli"
    assert row["trigger"] == "cli_exec"
    assert row["status"] == status
    assert row["meta"]["exit_code"] == exit_code
    assert row["meta"]["final_event"] == final_event
    assert "abc123secret" not in row["meta"]["command"]
    assert row["meta"]["command"].startswith("curl -H")
    assert row["finished_at"] is not None
