"""``GET /oauth-apps/match?service_uri=``: which OAuth apps serve a Service URI.

Plan: docs/plans/plugin_credential_slots_plan.md §1 (T2). Unit tests for the
match rule itself (normalisation, ``/`` boundary, ordering) live in
``tests/unit/test_oauth_app_match.py``.
"""
import uuid

from fastapi.testclient import TestClient

from tests.utils.oauth_app import OAUTH_APPS_URL, create_oauth_app, update_oauth_app
from tests.utils.user import create_random_user_with_headers

NEEDS_AGENT_STUBS = False
NEEDS_DEFAULT_CREDENTIALS = False

MATCH_URL = f"{OAUTH_APPS_URL}/match"


def _match(client: TestClient, headers: dict[str, str], service_uri: str) -> dict:
    r = client.get(MATCH_URL, headers=headers, params={"service_uri": service_uri})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == len(body["data"])
    return body


def test_match_returns_enabled_apps_longest_uri_first(
    client: TestClient, superuser_token_headers
) -> None:
    """
    1. Unauthenticated → 401
    2. Three apps cover one host at different depths; a sibling host does not
       → a normal user gets them longest-prefix first, five public fields each
    3. A slot that is not on a "/" boundary only gets the host-level app
    4. Disabling the deepest app drops it; re-enabling restores it
    5. Blank / hostless service_uri → 422 invalid_service_uri; no match → empty
    """
    su = superuser_token_headers
    host = f"erp-{uuid.uuid4().hex[:8]}.example.com"

    # ── Phase 1: auth ─────────────────────────────────────────────────
    r = client.get(MATCH_URL, params={"service_uri": f"https://{host}"})
    assert r.status_code == 401, r.text

    # ── Phase 2: ordering for a normal user ───────────────────────────
    top = create_oauth_app(client, su, api_base_url=f"https://{host}", issuer=None)
    deep = create_oauth_app(
        client, su, match_uris=[f"https://{host}/api/v2", "https://unrelated.example.com"]
    )
    mid = create_oauth_app(client, su, match_uris=[f"{host}/api"])
    sibling = create_oauth_app(client, su, match_uris=[f"https://{host}.evil.example"])
    _, uh = create_random_user_with_headers(client)

    body = _match(client, uh, f"HTTPS://{host.upper()}:443/api/v2/odoo/")
    assert [a["id"] for a in body["data"]] == [deep["id"], mid["id"], top["id"]]
    assert sibling["id"] not in {a["id"] for a in body["data"]}
    assert body["data"][0] == {
        "id": deep["id"],
        "name": deep["name"],
        "description": "Company ERP",
        "api_base_url": deep["api_base_url"],
        "match_uris": [f"https://{host}/api/v2", "https://unrelated.example.com"],
    }
    for leaked in ("client_id", "token_endpoint", "agent_params", "odoo_test"):
        assert leaked not in str(body)

    # ── Phase 3: "/" boundary ─────────────────────────────────────────
    body = _match(client, uh, f"{host}/apix")
    assert [a["id"] for a in body["data"]] == [top["id"]]

    # ── Phase 4: enabled only ─────────────────────────────────────────
    update_oauth_app(client, su, deep["id"], enabled=False)
    body = _match(client, uh, f"https://{host}/api/v2")
    assert [a["id"] for a in body["data"]] == [mid["id"], top["id"]]
    update_oauth_app(client, su, deep["id"], enabled=True)
    body = _match(client, uh, f"https://{host}/api/v2")
    assert [a["id"] for a in body["data"]] == [deep["id"], mid["id"], top["id"]]

    # ── Phase 5: invalid and empty ────────────────────────────────────
    for bad in ("https://", "   "):
        r = client.get(MATCH_URL, headers=uh, params={"service_uri": bad})
        assert r.status_code == 422, (bad, r.text)
        assert r.json()["detail"]["code"] == "invalid_service_uri"
    r = client.get(MATCH_URL, headers=uh, params={"service_uri": ""})
    assert r.status_code == 422, r.text
    r = client.get(MATCH_URL, headers=uh)
    assert r.status_code == 422, r.text
    assert _match(client, uh, f"https://nobody-{uuid.uuid4().hex[:8]}.example.com") == {
        "data": [],
        "count": 0,
    }
