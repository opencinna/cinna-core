"""Deleting a user anonymises them in the env audit log (plan D15, §7.2, §10.8).

Both delete routes (``DELETE /users/me`` and the superuser's
``DELETE /users/{id}``) strip the deleted user's identity from audit rows in
the same transaction, and the rows stay until normal retention:

- rows of envs they owned: ``owner_id`` NULL, ``owner_email`` "Deleted user";
- rows they acted on: ``actor_user_id`` NULL, ``actor_label`` "Deleted user",
  no ``meta.source_ip``;
- rows a superuser acted on (their env) keep the superuser's identity.

A later purge past ``ENV_AUDIT_LOG_RETENTION_DAYS`` removes them (seam:
``tests/utils/env_audit.purge_env_audit_log``). Free text (summary, detail,
output) is deliberately not scrubbed (D18), so it is not asserted here.
"""
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from tests.utils.agent import create_agent_via_api
from tests.utils.ai_credential import create_random_ai_credential
from tests.utils.background_tasks import drain_tasks
from tests.utils.env_audit import list_admin_action_logs, purge_env_audit_log
from tests.utils.environment import list_environments
from tests.utils.user import create_random_user_with_headers, promote_to_developer

API = settings.API_V1_STR
_DELETED = "Deleted user"


def _rows(client: TestClient, su: dict[str, str], env_id: str) -> list[dict]:
    return list_admin_action_logs(
        client, su, environment_id=env_id, include_noise=True, include_steps=True
    )["data"]


@pytest.mark.parametrize("route", ["me", "admin"])
def test_deleted_user_is_anonymised_in_env_audit_rows(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    route: str,
) -> None:
    """
    1. A developer builds an agent env, stops it from the owner UI, reads a
       logs snapshot and opens a terminal (unreachable env-core → a read row
       with ``source_ip``).
    2. The superuser starts the env (actor admin).
    3. The user is deleted (``/users/me`` or ``/users/{id}``).
    4. Every row of the env remains: owner anonymised; the user's own actor
       rows anonymised without ``source_ip``; the superuser's row keeps the
       superuser.
    5. A purge past retention removes them.
    """
    su = superuser_token_headers
    me = client.get(f"{API}/users/me", headers=su).json()
    user, headers = create_random_user_with_headers(client)
    promote_to_developer(client, su, user["id"])
    create_random_ai_credential(client, headers, set_default=True)

    agent = create_agent_via_api(client, headers)
    drain_tasks()
    env_id = list_environments(client, headers, agent["id"])["data"][0]["id"]

    r = client.post(f"{API}/environments/{env_id}/stop", headers=headers)
    assert r.status_code == 200, r.text
    drain_tasks()
    r = client.post(f"{API}/environments/{env_id}/start", headers=su)
    assert r.status_code == 200, r.text
    drain_tasks()
    r = client.get(f"{API}/environments/{env_id}/logs", headers=headers)
    assert r.status_code == 200, r.text

    raw = headers["Authorization"].removeprefix("Bearer ")
    with patch(
        "app.services.environments.agent_env_connector.agent_env_connector.open_shell_websocket",
        new=AsyncMock(side_effect=RuntimeError("no env-core in test")),
    ):
        try:
            with client.websocket_connect(
                f"{API}/env-console/{env_id}/terminal?token={raw}"
            ) as ws:
                ws.receive_text()
        except Exception:
            pass

    before = _rows(client, su, env_id)
    user_acted = {r["id"] for r in before if r["actor_user_id"] == user["id"]}
    admin_acted = {r["id"] for r in before if r["actor_user_id"] == me["id"]}
    terminal = [r for r in before if r["action"] == "terminal_session"]
    assert len(terminal) == 1 and "source_ip" in terminal[0]["meta"]
    assert terminal[0]["id"] in user_acted
    assert {"logs_snapshot", "stop"} <= {
        r["action"] for r in before if r["id"] in user_acted
    }
    assert admin_acted, "the superuser's start must be attributed to them"
    assert all(r["owner_id"] == user["id"] for r in before)

    if route == "me":
        r = client.delete(f"{API}/users/me", headers=headers)
    else:
        r = client.delete(f"{API}/users/{user['id']}", headers=su)
    assert r.status_code == 200, r.text
    drain_tasks()

    after = {r["id"]: r for r in _rows(client, su, env_id)}
    assert {r["id"] for r in before} <= set(after), "audit rows must survive the delete"
    for row_id in {r["id"] for r in before}:
        row = after[row_id]
        assert row["owner_id"] is None
        assert row["owner_email"] == _DELETED
    for row_id in user_acted:
        row = after[row_id]
        assert row["actor_user_id"] is None
        assert row["actor_label"] == _DELETED
        assert "source_ip" not in (row["meta"] or {})
    assert after[terminal[0]["id"]]["meta"]["exit_reason"] == "env_unreachable"
    for row_id in admin_acted:
        row = after[row_id]
        assert row["actor_user_id"] == me["id"]
        assert row["actor_label"] == me["email"]
        assert row["actor_type"] == "admin"
    assert not any(
        user["email"] in (r["owner_email"] or "") or user["email"] in (r["actor_label"] or "")
        for r in after.values()
    )

    purge_env_audit_log(
        db,
        now=datetime.now(UTC) + timedelta(days=settings.ENV_AUDIT_LOG_RETENTION_DAYS + 1),
    )
    assert _rows(client, su, env_id) == []
