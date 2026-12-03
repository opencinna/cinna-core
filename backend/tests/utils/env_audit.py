"""Helpers for the agent-environment audit log (env action logs) in tests.

HTTP wrappers for the owner endpoints (``/environments/{id}/action-logs``) and
the admin endpoints (``/admin/agent-environments/action-logs``), plus small
pure filters over the returned rows.

EXEMPTION from Rule 1 (``backend/tests/README.md``) for ``purge_env_audit_log``
only: retention runs in an hourly scheduler that never ticks under
``settings.TESTING`` and has no HTTP surface, so calling
``EnvAuditRetentionService.purge`` on the test session is the only test
surface it has. The import lives here so test files stay free of it (same
pattern as ``tests/utils/status_repair.py``).
"""
from datetime import datetime

from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings

_ENV_BASE = f"{settings.API_V1_STR}/environments"
_ADMIN_BASE = f"{settings.API_V1_STR}/admin/agent-environments/action-logs"


# ── Owner endpoints ──────────────────────────────────────────────────────────


def get_env_action_logs(
    client: TestClient,
    headers: dict[str, str],
    env_id: str,
    **params,
) -> dict:
    """GET /environments/{env_id}/action-logs → ``{data, count}``.

    Defaults to ``limit=200`` so a scenario sees every row it produced.
    """
    params.setdefault("limit", 200)
    r = client.get(f"{_ENV_BASE}/{env_id}/action-logs", headers=headers, params=params)
    assert r.status_code == 200, f"GET env action-logs failed: {r.text}"
    return r.json()


def get_env_action_log_detail(
    client: TestClient,
    headers: dict[str, str],
    env_id: str,
    log_id: str,
) -> dict:
    """GET /environments/{env_id}/action-logs/{log_id} → ``{log, steps, outputs}``."""
    r = client.get(f"{_ENV_BASE}/{env_id}/action-logs/{log_id}", headers=headers)
    assert r.status_code == 200, f"GET env action-log detail failed: {r.text}"
    return r.json()


# ── Admin endpoints ──────────────────────────────────────────────────────────


def list_admin_action_logs(
    client: TestClient,
    headers: dict[str, str],
    **params,
) -> dict:
    """GET /admin/agent-environments/action-logs → ``{data, count}``.

    List params (``action=[...]``) are sent as repeated query keys.
    Defaults to ``limit=200``.
    """
    params.setdefault("limit", 200)
    r = client.get(_ADMIN_BASE, headers=headers, params=params)
    assert r.status_code == 200, f"GET admin action-logs failed: {r.text}"
    return r.json()


def get_admin_action_log_detail(
    client: TestClient,
    headers: dict[str, str],
    log_id: str,
) -> dict:
    """GET /admin/agent-environments/action-logs/{log_id}."""
    r = client.get(f"{_ADMIN_BASE}/{log_id}", headers=headers)
    assert r.status_code == 200, f"GET admin action-log detail failed: {r.text}"
    return r.json()


def get_admin_action_log_catalog(
    client: TestClient,
    headers: dict[str, str],
) -> dict:
    """GET /admin/agent-environments/action-logs/catalog."""
    r = client.get(f"{_ADMIN_BASE}/catalog", headers=headers)
    assert r.status_code == 200, f"GET admin action-log catalog failed: {r.text}"
    return r.json()


# ── Row filters (pure) ───────────────────────────────────────────────────────


def roots(rows: list[dict], action: str | None = None) -> list[dict]:
    """Operation roots, optionally of one action (newest first, as listed)."""
    return [
        r for r in rows
        if r["kind"] == "operation" and (action is None or r["action"] == action)
    ]


def only_root(rows: list[dict], action: str) -> dict:
    """The single operation root of ``action``; fails when there is not exactly one."""
    found = roots(rows, action)
    assert len(found) == 1, (
        f"expected one {action!r} root, got {len(found)}: "
        f"{[(r['kind'], r['action'], r['trigger']) for r in rows]}"
    )
    return found[0]


def rows_of(rows: list[dict], *, kind: str, action: str | None = None) -> list[dict]:
    """Rows of one kind (and action)."""
    return [r for r in rows if r["kind"] == kind and (action is None or r["action"] == action)]


# ── Retention seam (Rule 1 exemption, see module docstring) ──────────────────


def purge_env_audit_log(db: Session, now: datetime | None = None) -> int:
    """Run one retention pass on the test session; returns rows deleted."""
    from app.services.environments.env_audit.retention import EnvAuditRetentionService

    return EnvAuditRetentionService.purge(db, now=now)
