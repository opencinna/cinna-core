"""Helpers for Agent Details API tests (``GET /agents/{id}/details`` and
``GET /catalog/items/{uuid}/details``).

``AgentDetailsCacheService``'s 30 s per-env rate limiter is module-level,
process-global state with no API surface, like the agent-status limiter in
``tests/utils/agent.py``. The import is isolated here so test files stay free
of ``app.services`` imports.
"""
from fastapi.testclient import TestClient

from app.core.config import settings

API = settings.API_V1_STR


def clear_agent_details_rate_limit() -> None:
    """Forget every env's last Details fetch (call before and after a test)."""
    from app.services.agents.agent_details import cache as _mod

    _mod._rate_limit_lock.clear()


def get_agent_details(
    client: TestClient,
    headers: dict[str, str],
    agent_id: str,
    *,
    if_none_match: str | None = None,
    expected_status: int = 200,
):
    """``GET /agents/{id}/details``; returns the raw response (headers matter)."""
    h = dict(headers)
    if if_none_match is not None:
        h["If-None-Match"] = if_none_match
    r = client.get(f"{API}/agents/{agent_id}/details", headers=h)
    assert r.status_code == expected_status, (
        f"agent details: expected {expected_status}, got {r.status_code}: {r.text}"
    )
    return r


def refresh_agent_details(
    client: TestClient,
    headers: dict[str, str],
    agent_id: str,
    *,
    expected_status: int = 200,
):
    """``POST /agents/{id}/details/refresh``; returns the raw response."""
    r = client.post(f"{API}/agents/{agent_id}/details/refresh", headers=headers)
    assert r.status_code == expected_status, (
        f"agent details refresh: expected {expected_status}, got {r.status_code}: {r.text}"
    )
    return r
