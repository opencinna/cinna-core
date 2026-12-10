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
        "default_service_uri": deep["default_service_uri"],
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


def test_match_on_a_default_service_uri_ranks_that_app_first(
    client: TestClient, superuser_token_headers
) -> None:
    """
    Plan: docs/plans/oauth_app_default_service_uri_plan.md §3 (D4, D5).
      1. /match?service_uri=<default> → 200, that app first, with
         default_service_uri in the payload (and in /oauth-apps)
      2. The tier is exact: another case does not hit it
      3. An app whose match_uris read the same value as a bare host still
         matches, below the exact app
      4. A URL slot matches as before (no exact tier involved)
      5. After the admin changes the default, the new value matches and the
         old one no longer does
      6. A disabled app is not matched through its default
    """
    su = superuser_token_headers
    tag = uuid.uuid4().hex[:8]
    host = f"do-{tag}.example.com"
    default = f"com.example.do-{tag}"
    app = create_oauth_app(client, su, api_base_url=f"https://{host}")
    assert app["default_service_uri"] == default
    # Reads the reverse-domain id as a host, with a long path prefix.
    bare = create_oauth_app(client, su, match_uris=[f"{default}"])
    _, uh = create_random_user_with_headers(client)

    # ── Phase 1: exact default → that app first ───────────────────────
    body = _match(client, uh, default)
    assert [a["id"] for a in body["data"]] == [app["id"], bare["id"]]
    assert body["data"][0]["default_service_uri"] == default
    listed = client.get(OAUTH_APPS_URL, headers=uh).json()["data"]
    assert next(a for a in listed if a["id"] == app["id"])["default_service_uri"] == default

    # ── Phase 2: exact, case-sensitive ────────────────────────────────
    upper = _match(client, uh, default.upper())
    assert [a["id"] for a in upper["data"]] == [bare["id"]]

    # ── Phase 4: a URL slot is unchanged ──────────────────────────────
    url_match = _match(client, uh, f"https://{host}/api/v2")
    assert [a["id"] for a in url_match["data"]] == [app["id"]]

    # ── Phase 5: a changed default matches; the old one does not ─────
    new_default = f"com.example.moved-{tag}"
    update_oauth_app(client, su, app["id"], default_service_uri=new_default)
    assert [a["id"] for a in _match(client, uh, new_default)["data"]] == [app["id"]]
    assert [a["id"] for a in _match(client, uh, default)["data"]] == [bare["id"]]

    # ── Phase 6: disabled → no exact match ────────────────────────────
    update_oauth_app(client, su, app["id"], enabled=False)
    assert _match(client, uh, new_default)["data"] == []
