"""
Env audit log retention (plan §7.1, §10.6).

Coverage (API for setup and verification; the purge itself through the
documented seam ``tests/utils/env_audit.purge_env_audit_log``, as the hourly
retention scheduler never runs under ``TESTING``):

  1. A purge past ``ENV_AUDIT_LOG_RETENTION_DAYS`` deletes the rows of a
     healthy env and their captured output (the detail 404s), but keeps the
     newest critical-cause step of an env that is still in critical state
     plus the root operation it belongs to (not the newer read error).
  2. A purge inside the retention window deletes nothing.
  3. An ``in_progress`` root older than 6 h is marked ``interrupted`` (and is
     no longer noise); a younger one is left alone.

Notes:
  "Purge keeps the critical cause row, not a read error" depends on review fix
  2 (docs/plans/agent_env_audit_log_review_p1p3.md). The setting validator
  (``ENV_AUDIT_LOG_RETENTION_DAYS=0`` rejected) is unit-tested in
  ``tests/unit/test_env_audit_context.py``.
"""
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from app.services.environments.adapters.base import CommandResult
from tests.utils.agent import create_agent_via_api
from tests.utils.background_tasks import drain_tasks
from tests.utils.env_audit import (
    get_env_action_logs,
    list_admin_action_logs,
    purge_env_audit_log,
    roots,
)
from tests.utils.environment import get_environment, list_environments

_BASE = f"{settings.API_V1_STR}/environments"
_ADMIN_LOGS = f"{settings.API_V1_STR}/admin/agent-environments/action-logs"
_CONNECTOR = "app.services.environments.agent_env_connector.agent_env_connector"
_FINISH = "app.services.environments.env_audit.writer.EnvAuditWriter.finish_operation"


def _agent_with_env(client: TestClient, headers: dict[str, str]) -> str:
    agent = create_agent_via_api(client, headers)
    drain_tasks()
    return list_environments(client, headers, agent["id"])["data"][0]["id"]


def _post(client: TestClient, headers: dict[str, str], env_id: str, action: str) -> None:
    r = client.post(f"{_BASE}/{env_id}/{action}", headers=headers)
    assert r.status_code == 200, f"{action} failed: {r.text}"
    drain_tasks()


def _all_rows(client, headers, env_id: str) -> list[dict]:
    return list_admin_action_logs(
        client, headers, environment_id=env_id, include_noise=True, include_steps=True
    )["data"]


def _past_retention() -> datetime:
    return datetime.now(UTC) + timedelta(days=settings.ENV_AUDIT_LOG_RETENTION_DAYS + 1)


def test_purge_deletes_old_rows_but_keeps_the_critical_cause_row(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
    db: Session,
) -> None:
    """
    1. Env A: built, stopped and started (rows with captured output).
    2. Env B: a start whose setup script fails → critical; then a terminal
       read that errors (newer error row, but a read).
    3. Purge "now" → nothing deleted.
    4. Purge past retention → every row of A is gone (its output detail
       404s); B keeps exactly its ``workspace_setup_script`` step and that step's root.
    """
    headers = superuser_token_headers
    adapter = patch_environment_adapter._test_adapter
    adapter.persistent_container = True

    env_a = _agent_with_env(client, headers)
    _post(client, headers, env_a, "stop")
    _post(client, headers, env_a, "start")
    with_output = [r for r in _all_rows(client, headers, env_a) if r["has_output"]]
    assert with_output, "env A should have captured output"

    env_b = _agent_with_env(client, headers)
    _post(client, headers, env_b, "stop")
    ws = Path(settings.ENV_INSTANCES_DIR) / env_b / "app" / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "agent_env_setup.sh").write_text("exit 2\n")
    adapter.setup_script_result = CommandResult(exit_code=2, stdout="E: nope", stderr="")
    _post(client, headers, env_b, "start")
    assert get_environment(client, headers, env_b)["critical_state"] is True

    raw = headers["Authorization"].removeprefix("Bearer ")
    with patch(
        f"{_CONNECTOR}.open_shell_websocket",
        new=AsyncMock(side_effect=RuntimeError("no env-core in test")),
    ):
        try:
            with client.websocket_connect(
                f"{settings.API_V1_STR}/env-console/{env_b}/terminal?token={raw}"
            ) as sock:
                sock.receive_text()
        except Exception:
            pass
    b_rows = _all_rows(client, headers, env_b)
    assert any(r["kind"] == "read" and r["status"] == "error" for r in b_rows)
    cause_step = next(r for r in b_rows if r["action"] == "workspace_setup_script")
    assert cause_step["status"] == "error" and cause_step["kind"] == "step"

    a_count = len(_all_rows(client, headers, env_a))
    assert purge_env_audit_log(db) == 0
    assert len(_all_rows(client, headers, env_a)) == a_count

    deleted = purge_env_audit_log(db, now=_past_retention())
    # B keeps the cause step and the root operation it belongs to.
    assert deleted >= a_count + len(b_rows) - 2

    kept = _all_rows(client, headers, env_b)
    print("KEPT", [(r["action"], r["kind"], r["status"]) for r in kept])
    root = next(r for r in kept if r["id"] == cause_step["operation_id"])
    assert {r["id"] for r in kept} == {cause_step["id"], root["id"]}
    assert root["action"] == "start"
    if root["has_output"]:
        detail = client.get(f"{_ADMIN_LOGS}/{root['id']}", headers=headers)
        assert detail.status_code == 200
        assert detail.json()["outputs"]

    assert _all_rows(client, headers, env_a) == []
    for row in with_output:
        assert client.get(f"{_ADMIN_LOGS}/{row['id']}", headers=headers).status_code == 404

    kept = _all_rows(client, headers, env_b)
    assert {r["id"] for r in kept} == {cause_step["id"], cause_step["operation_id"]}
    assert next(r for r in kept if r["id"] == cause_step["id"])["cause"] == "setup_script_failed"


def test_purge_marks_stale_in_progress_roots_interrupted(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
) -> None:
    """
    1. A stop whose root is never finished (the finish is dropped, as when the
       process dies mid-operation) stays ``in_progress``.
    2. Purge 1 h later → still ``in_progress``.
    3. Purge 7 h later → ``interrupted``, not noise, not deleted.
    """
    headers = superuser_token_headers
    env_id = _agent_with_env(client, headers)

    with patch(_FINISH):
        _post(client, headers, env_id, "stop")

    def _stop_root() -> dict:
        rows = get_env_action_logs(client, headers, env_id)["data"]
        found = roots(rows, "stop")
        assert len(found) == 1
        return found[0]

    stuck = _stop_root()
    assert stuck["status"] == "in_progress"
    assert stuck["finished_at"] is None

    purge_env_audit_log(db, now=datetime.now(UTC) + timedelta(hours=1))
    assert _stop_root()["status"] == "in_progress"

    purge_env_audit_log(db, now=datetime.now(UTC) + timedelta(hours=7))
    after = _stop_root()
    assert after["id"] == stuck["id"]
    assert after["status"] == "interrupted"
    assert after["is_noise"] is False
    # Interruptions are never noise, so the default admin list shows them.
    default = list_admin_action_logs(client, headers, environment_id=env_id)["data"]
    assert stuck["id"] in {r["id"] for r in default}
