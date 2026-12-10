"""OAuth Applications registry: admin CRUD, discovery and the user picker list.

Plan: docs/plans/oauth2_app_credentials_plan.md §1.1–1.4, §4.1 (D-2, D-4, D-5,
D-10). Everything goes through the API; discovery reaches the provider only
through the patched ``provider_http_client`` seam (``tests/utils/oauth_app.py``).
"""
import gzip
import json
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from tests.utils.oauth_app import (
    ADMIN_OAUTH_APPS_URL,
    CLIENT_SECRET,
    OAUTH_APPS_URL,
    ODOO_BROWSER,
    create_oauth2_app_credential,
    create_oauth_app,
    fake_provider,
    oauth_app_payload,
    odoo_discovery_document,
    update_oauth_app,
)
from tests.utils.user import create_random_user_with_headers

NEEDS_AGENT_STUBS = False
NEEDS_DEFAULT_CREDENTIALS = False

API = settings.API_V1_STR


def _assert_no_secret(text: str) -> None:
    assert "client_secret_encrypted" not in text
    assert CLIENT_SECRET not in text
    assert '"client_secret"' not in text


def test_non_superuser_is_refused_on_every_admin_route(
    client: TestClient, superuser_token_headers
) -> None:
    """
    1. A normal user gets 403 on list, create, get, patch, delete, discover
    2. Nothing was created by the refused POST
    3. The user list without auth is 401
    """
    app = create_oauth_app(client, superuser_token_headers)
    _, uh = create_random_user_with_headers(client)
    url = f"{ADMIN_OAUTH_APPS_URL}/{app['id']}"

    refused = [
        client.get(ADMIN_OAUTH_APPS_URL, headers=uh),
        client.post(ADMIN_OAUTH_APPS_URL, headers=uh, json=oauth_app_payload(name="nope-app")),
        client.get(url, headers=uh),
        client.patch(url, headers=uh, json={"enabled": False}),
        client.delete(url, headers=uh),
        client.post(
            f"{ADMIN_OAUTH_APPS_URL}/discover", headers=uh, json={"issuer_url": ODOO_BROWSER}
        ),
    ]
    for r in refused:
        assert r.status_code == 403, (r.request.method, r.request.url, r.text)

    listed = client.get(ADMIN_OAUTH_APPS_URL, headers=superuser_token_headers).json()
    assert "nope-app" not in [a["name"] for a in listed["data"]]
    assert client.get(url, headers=superuser_token_headers).json()["enabled"] is True

    assert client.get(OAUTH_APPS_URL).status_code == 401


def test_admin_create_get_list_patch_never_return_the_secret(
    client: TestClient, superuser_token_headers
) -> None:
    """
    1. Create → 201, has_client_secret true, redirect_uri = GOOGLE_CREDENTIALS_REDIRECT_URI
    2. Get and list carry the same app; list has redirect_uri and count
    3. PATCH without client_secret, and with null, keeps it
    4. PATCH with a new value replaces it (still only has_client_secret)
    5. PATCH "" clears it (with auth method none, which forbids a secret)
    6. No response ever carries the secret
    """
    su = superuser_token_headers
    redirect_uri = settings.GOOGLE_CREDENTIALS_REDIRECT_URI

    created = create_oauth_app(client, su, scopes="  all   read ")
    assert created["has_client_secret"] is True
    assert created["redirect_uri"] == redirect_uri
    assert created["scopes"] == "all read"
    assert created["token_endpoint_auth_method"] == "client_secret_basic"
    assert created["use_pkce"] is True and created["enabled"] is True
    assert created["credential_count"] == 0
    assert created["agent_params"] == {"database": "odoo_test"}
    assert "client_secret" not in created

    got = client.get(f"{ADMIN_OAUTH_APPS_URL}/{created['id']}", headers=su)
    assert got.status_code == 200, got.text
    assert got.json()["name"] == created["name"]
    assert got.json()["redirect_uri"] == redirect_uri

    listed = client.get(ADMIN_OAUTH_APPS_URL, headers=su)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["redirect_uri"] == redirect_uri
    assert body["count"] == len(body["data"])
    item = next(a for a in body["data"] if a["id"] == created["id"])
    assert item["has_client_secret"] is True and item["redirect_uri"] == redirect_uri

    kept = update_oauth_app(client, su, created["id"], description="Renamed ERP")
    assert kept["description"] == "Renamed ERP" and kept["has_client_secret"] is True
    kept_null = update_oauth_app(client, su, created["id"], client_secret=None)
    assert kept_null["has_client_secret"] is True

    replaced = update_oauth_app(client, su, created["id"], client_secret="another-secret-value")
    assert replaced["has_client_secret"] is True

    cleared = update_oauth_app(
        client, su, created["id"], client_secret="", token_endpoint_auth_method="none"
    )
    assert cleared["has_client_secret"] is False
    assert cleared["token_endpoint_auth_method"] == "none"

    for r in (got, listed):
        _assert_no_secret(r.text)
    for body in (created, kept, kept_null, replaced, cleared):
        assert "client_secret" not in body
        assert "another-secret-value" not in str(body) and CLIENT_SECRET not in str(body)


def test_admin_validation_errors(client: TestClient, superuser_token_headers) -> None:
    """
    1. Non-http(s) URL → 422 (schema)
    2. Auth method none without PKCE → 422 oauth_app_invalid
    3. Auth method none with a secret → 422 oauth_app_invalid
    4. client_secret_post / client_secret_basic without a secret → 422 oauth_app_invalid
    5. Clearing the secret of a basic app via PATCH → 422 oauth_app_invalid
    6. Duplicate name → 409 oauth_app_name_taken (create and rename)
    7. Unknown id on GET / PATCH / DELETE → 404 oauth_app_not_found
    """
    su = superuser_token_headers

    for field, value in (
        ("authorization_endpoint", "ftp://odoo.example.com/oauth2/authorize"),
        ("token_endpoint", "javascript:alert(1)"),
        ("userinfo_endpoint", "not a url"),
    ):
        r = client.post(ADMIN_OAUTH_APPS_URL, headers=su, json=oauth_app_payload(**{field: value}))
        assert r.status_code == 422, (field, r.text)

    cases = [
        {"token_endpoint_auth_method": "none", "use_pkce": False, "client_secret": None},
        {"token_endpoint_auth_method": "none", "use_pkce": True},
        {"token_endpoint_auth_method": "client_secret_post", "client_secret": None},
        {"token_endpoint_auth_method": "client_secret_basic", "client_secret": ""},
    ]
    for over in cases:
        r = client.post(ADMIN_OAUTH_APPS_URL, headers=su, json=oauth_app_payload(**over))
        assert r.status_code == 422, (over, r.text)
        assert r.json()["detail"]["code"] == "oauth_app_invalid", over

    public_client = create_oauth_app(
        client, su, token_endpoint_auth_method="none", client_secret=None
    )
    assert public_client["has_client_secret"] is False

    basic = create_oauth_app(client, su)
    r = client.patch(
        f"{ADMIN_OAUTH_APPS_URL}/{basic['id']}", headers=su, json={"client_secret": ""}
    )
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "oauth_app_invalid"
    assert client.get(
        f"{ADMIN_OAUTH_APPS_URL}/{basic['id']}", headers=su
    ).json()["has_client_secret"] is True

    dup = client.post(ADMIN_OAUTH_APPS_URL, headers=su, json=oauth_app_payload(name=basic["name"]))
    assert dup.status_code == 409, dup.text
    assert dup.json()["detail"]["code"] == "oauth_app_name_taken"
    rename = client.patch(
        f"{ADMIN_OAUTH_APPS_URL}/{public_client['id']}", headers=su, json={"name": basic["name"]}
    )
    assert rename.status_code == 409, rename.text
    assert rename.json()["detail"]["code"] == "oauth_app_name_taken"

    unknown = f"{ADMIN_OAUTH_APPS_URL}/{uuid.uuid4()}"
    for r in (
        client.get(unknown, headers=su),
        client.patch(unknown, headers=su, json={"description": "x"}),
        client.delete(unknown, headers=su),
    ):
        assert r.status_code == 404, r.text
        assert r.json()["detail"]["code"] == "oauth_app_not_found"


def test_delete_in_use_is_409_until_the_credential_is_gone(
    client: TestClient, superuser_token_headers
) -> None:
    """
    1. A user's oauth2_app credential references the app → credential_count 1
    2. DELETE → 409 oauth_app_in_use with credential_count 1; app still there
    3. The credential is deleted → DELETE 204 → GET 404
    """
    su = superuser_token_headers
    app = create_oauth_app(client, su)
    _, uh = create_random_user_with_headers(client)
    cred = create_oauth2_app_credential(client, uh, app["id"])

    got = client.get(f"{ADMIN_OAUTH_APPS_URL}/{app['id']}", headers=su).json()
    assert got["credential_count"] == 1

    r = client.delete(f"{ADMIN_OAUTH_APPS_URL}/{app['id']}", headers=su)
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "oauth_app_in_use"
    assert detail["credential_count"] == 1
    assert detail["message"]
    assert client.get(f"{ADMIN_OAUTH_APPS_URL}/{app['id']}", headers=su).status_code == 200

    gone = client.delete(f"{API}/credentials/{cred['id']}", headers=uh)
    assert gone.status_code == 200, gone.text

    r = client.delete(f"{ADMIN_OAUTH_APPS_URL}/{app['id']}", headers=su)
    assert r.status_code == 204, r.text
    r = client.get(f"{ADMIN_OAUTH_APPS_URL}/{app['id']}", headers=su)
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "oauth_app_not_found"


def test_discover_rfc8414_document(client: TestClient, superuser_token_headers) -> None:
    """The RFC 8414 location answers first; the prefill fields are mapped."""
    with fake_provider() as fake:
        fake.routes[("GET", f"{ODOO_BROWSER}/.well-known/oauth-authorization-server")] = (
            200, odoo_discovery_document(),
        )
        r = client.post(
            f"{ADMIN_OAUTH_APPS_URL}/discover",
            headers=superuser_token_headers,
            json={"issuer_url": f"{ODOO_BROWSER}/"},
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body == {
        "issuer": ODOO_BROWSER,
        "authorization_endpoint": f"{ODOO_BROWSER}/oauth2/authorize",
        "token_endpoint": f"{ODOO_BROWSER}/oauth2/token",
        "revocation_endpoint": f"{ODOO_BROWSER}/oauth2/revoke",
        "userinfo_endpoint": f"{ODOO_BROWSER}/oauth2/userinfo",
        "scopes_supported": ["all"],
        "token_endpoint_auth_methods_supported": [
            "client_secret_basic", "client_secret_post", "none",
        ],
        "code_challenge_methods_supported": ["S256"],
    }
    assert [c.url for c in fake.requests] == [
        f"{ODOO_BROWSER}/.well-known/oauth-authorization-server"
    ]


def test_discover_falls_back_to_openid_configuration(
    client: TestClient, superuser_token_headers
) -> None:
    """RFC 8414 404s → the OpenID Connect document is used."""
    issuer = "https://idp.example.com/realms/acme"
    oidc = {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/protocol/openid-connect/auth",
        "token_endpoint": f"{issuer}/protocol/openid-connect/token",
        "userinfo_endpoint": f"{issuer}/protocol/openid-connect/userinfo",
    }
    with fake_provider() as fake:
        fake.routes[("GET", f"{issuer}/.well-known/openid-configuration")] = (200, oidc)
        r = client.post(
            f"{ADMIN_OAUTH_APPS_URL}/discover",
            headers=superuser_token_headers,
            json={"issuer_url": issuer},
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["authorization_endpoint"] == oidc["authorization_endpoint"]
    assert body["token_endpoint"] == oidc["token_endpoint"]
    assert body["userinfo_endpoint"] == oidc["userinfo_endpoint"]
    assert body["revocation_endpoint"] is None
    assert [c.url for c in fake.requests] == [
        "https://idp.example.com/.well-known/oauth-authorization-server/realms/acme",
        f"{issuer}/.well-known/openid-configuration",
    ]


def test_discover_failure_is_502_discovery_failed(
    client: TestClient, superuser_token_headers
) -> None:
    """Both locations fail (404, then a document without endpoints) → 502."""
    with fake_provider() as fake:
        fake.routes[("GET", f"{ODOO_BROWSER}/.well-known/openid-configuration")] = (
            200, {"issuer": ODOO_BROWSER},
        )
        r = client.post(
            f"{ADMIN_OAUTH_APPS_URL}/discover",
            headers=superuser_token_headers,
            json={"issuer_url": ODOO_BROWSER},
        )
    assert r.status_code == 502, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "discovery_failed"
    assert "oauth-authorization-server" in detail["message"]
    assert "openid-configuration" in detail["message"]
    assert len(fake.requests) == 2


_OVER_DISCOVERY_CAP = b" " * (2 * 1024 * 1024)
_DISCOVERY_JSON = json.dumps(odoo_discovery_document()).encode()


def _discovery_answer(status: int, wire: bytes, encoding: str | None) -> httpx.Response:
    async def body() -> AsyncIterator[bytes]:
        yield wire

    headers = {"Content-Encoding": encoding} if encoding else {}
    return httpx.Response(status, headers=headers, content=body())


@pytest.mark.parametrize(
    ("status", "wire", "encoding", "outcome"),
    [
        (200, _OVER_DISCOVERY_CAP, None, "response too large"),
        (200, gzip.compress(_OVER_DISCOVERY_CAP), "gzip", "response too large"),
        (
            200,
            gzip.compress(gzip.compress(_DISCOVERY_JSON)),
            "gzip, gzip",
            "request failed: DecodingError",
        ),
        (503, _OVER_DISCOVERY_CAP, None, "HTTP 503"),
        (503, b"x", "gzip, gzip", "HTTP 503"),
    ],
    ids=["large-200", "gzip-bomb-200", "stacked-200", "large-503", "stacked-503"],
)
def test_discover_names_the_outcome_of_an_unusable_body(
    client: TestClient,
    superuser_token_headers,
    status: int,
    wire: bytes,
    encoding: str | None,
    outcome: str,
) -> None:
    """A non-200 reports its status whatever its body is."""
    url = f"{ODOO_BROWSER}/.well-known/oauth-authorization-server"
    with fake_provider() as fake:
        fake.routes[("GET", url)] = _discovery_answer(status, wire, encoding)
        r = client.post(
            f"{ADMIN_OAUTH_APPS_URL}/discover",
            headers=superuser_token_headers,
            json={"issuer_url": ODOO_BROWSER},
        )
    assert r.status_code == 502, r.text
    assert f"{url} ({outcome})" in r.json()["detail"]["message"]
    assert fake.requests[0].headers["accept-encoding"] == "identity"


def test_discover_accepts_a_gzipped_document(
    client: TestClient, superuser_token_headers
) -> None:
    with fake_provider() as fake:
        fake.routes[("GET", f"{ODOO_BROWSER}/.well-known/oauth-authorization-server")] = (
            _discovery_answer(200, gzip.compress(_DISCOVERY_JSON), "gzip")
        )
        r = client.post(
            f"{ADMIN_OAUTH_APPS_URL}/discover",
            headers=superuser_token_headers,
            json={"issuer_url": ODOO_BROWSER},
        )
    assert r.status_code == 200, r.text
    assert r.json()["issuer"] == ODOO_BROWSER


def test_user_list_shows_only_enabled_apps_with_four_fields(
    client: TestClient, superuser_token_headers
) -> None:
    """
    1. Enabled app listed with exactly {id, name, description, api_base_url, match_uris}
    2. A disabled app is not listed; re-enabling lists it again
    3. No endpoint, client or agent_params data leaks to users
    """
    su = superuser_token_headers
    enabled = create_oauth_app(client, su)
    disabled = create_oauth_app(client, su, enabled=False)
    _, uh = create_random_user_with_headers(client)

    r = client.get(OAUTH_APPS_URL, headers=uh)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == len(body["data"])
    by_id = {a["id"]: a for a in body["data"]}
    assert disabled["id"] not in by_id
    assert by_id[enabled["id"]] == {
        "id": enabled["id"],
        "name": enabled["name"],
        "description": "Company ERP",
        "api_base_url": enabled["api_base_url"],
        "match_uris": enabled["match_uris"],
        "default_service_uri": enabled["default_service_uri"],
    }
    assert by_id[enabled["id"]]["match_uris"] == [enabled["api_base_url"]]
    for leaked in ("client_id", "token_endpoint", "agent_params", "odoo_test", CLIENT_SECRET):
        assert leaked not in r.text

    update_oauth_app(client, su, disabled["id"], enabled=True)
    ids = [a["id"] for a in client.get(OAUTH_APPS_URL, headers=uh).json()["data"]]
    assert disabled["id"] in ids


def test_admin_issuer_and_match_uris_lifecycle(
    client: TestClient, superuser_token_headers
) -> None:
    """
    Plan: docs/plans/plugin_credential_slots_plan.md §1 (T3).
      1. Create with issuer + api_base_url → match_uris defaults to both; issuer round-trips
      2. Same host in issuer and api_base_url → one default entry (normalised dedupe)
      3. An explicit list on create is kept (trimmed, deduped on the normalised form)
      4. PATCH api_base_url leaves match_uris alone; PATCH null leaves it alone
      5. PATCH a list replaces it; PATCH [] resets to [issuer, api_base_url]
      6. PATCH issuer round-trips and drives the next reset
      7. > 20 entries, an unnormalisable entry, a non-http issuer → 422 on create and PATCH
    """
    su = superuser_token_headers
    issuer = "https://sso.example.com"
    api = "https://api.example.com/v1"

    # ── Phase 1: defaults from issuer + api_base_url ──────────────────
    app = create_oauth_app(client, su, issuer=issuer, api_base_url=api)
    assert app["issuer"] == issuer
    assert app["match_uris"] == [issuer, api]
    got = client.get(f"{ADMIN_OAUTH_APPS_URL}/{app['id']}", headers=su).json()
    assert got["issuer"] == issuer and got["match_uris"] == [issuer, api]
    listed = client.get(ADMIN_OAUTH_APPS_URL, headers=su).json()["data"]
    assert next(a for a in listed if a["id"] == app["id"])["match_uris"] == [issuer, api]

    # ── Phase 2: issuer equal to api_base_url (after normalisation) ───
    same = create_oauth_app(
        client, su, issuer="https://odoo.example.com", api_base_url="https://ODOO.example.com/"
    )
    assert same["match_uris"] == ["https://odoo.example.com"]
    no_issuer = create_oauth_app(client, su, api_base_url=api)
    assert no_issuer["issuer"] is None and no_issuer["match_uris"] == [api]

    # ── Phase 3: explicit list kept ───────────────────────────────────
    explicit = create_oauth_app(
        client,
        su,
        issuer=issuer,
        match_uris=[" https://do.example.com ", "do.example.com/", "erp.example.com:8069"],
    )
    assert explicit["match_uris"] == ["https://do.example.com", "erp.example.com:8069"]

    # ── Phase 4: api_base_url edit (and null) leaves match_uris ───────
    moved = update_oauth_app(client, su, app["id"], api_base_url="https://api2.example.com")
    assert moved["api_base_url"] == "https://api2.example.com"
    assert moved["match_uris"] == [issuer, api]
    assert update_oauth_app(client, su, app["id"], match_uris=None)["match_uris"] == [issuer, api]

    # ── Phase 5: replace, then reset with [] ──────────────────────────
    replaced = update_oauth_app(client, su, app["id"], match_uris=["https://x.example.com/a"])
    assert replaced["match_uris"] == ["https://x.example.com/a"]
    reset = update_oauth_app(client, su, app["id"], match_uris=[])
    assert reset["match_uris"] == [issuer, "https://api2.example.com"]

    # ── Phase 6: issuer edit round-trips and feeds the next reset ─────
    new_issuer = "https://login.example.com"
    reissued = update_oauth_app(client, su, app["id"], issuer=new_issuer)
    assert reissued["issuer"] == new_issuer
    assert reissued["match_uris"] == [issuer, "https://api2.example.com"]
    reset = update_oauth_app(client, su, app["id"], match_uris=[])
    assert reset["match_uris"] == [new_issuer, "https://api2.example.com"]

    # ── Phase 7: validation ───────────────────────────────────────────
    too_many = [f"https://h{i}.example.com" for i in range(21)]
    for body in (
        {"match_uris": too_many},
        {"match_uris": ["https://"]},
        {"match_uris": ["a.example.com/" + "x" * 2048]},
        {"issuer": "ftp://sso.example.com"},
    ):
        r = client.post(ADMIN_OAUTH_APPS_URL, headers=su, json=oauth_app_payload(**body))
        assert r.status_code == 422, (body, r.text)
        r = client.patch(f"{ADMIN_OAUTH_APPS_URL}/{app['id']}", headers=su, json=body)
        assert r.status_code == 422, (body, r.text)
    exactly_20 = create_oauth_app(client, su, match_uris=too_many[:20])
    assert len(exactly_20["match_uris"]) == 20
    # The rejected PATCHes changed nothing.
    final = client.get(f"{ADMIN_OAUTH_APPS_URL}/{app['id']}", headers=su).json()
    assert final["match_uris"] == [new_issuer, "https://api2.example.com"]
    assert final["issuer"] == new_issuer


# ── Default Service URI (docs/plans/oauth_app_default_service_uri_plan.md §3) ─
# Derivation rule unit tests: tests/unit/test_oauth_app_match.py. Propagation
# of a changed default to credentials and agents (S5):
# tests/api/credentials/test_oauth2_app_env_sync.py.


def test_default_service_uri_create_derive_clash_and_validation(
    client: TestClient, superuser_token_headers
) -> None:
    """
    1. Create without the field → derived from the issuer host, reversed;
       admin detail, admin list and the user list carry it
    2. null / "" on create → derived (api_base_url, then match_uris)
    3. No usable host → local.<slug(name)>
    4. A second / third app with the same host → "-2" / "-3"
    5. An explicit value is stored stripped and lowercased
    6. An explicit value another app holds (plain or suffixed) → 409
       oauth_app_service_uri_taken; nothing is created
    7. An invalid explicit value → 422
    """
    su = superuser_token_headers
    tag = uuid.uuid4().hex[:8]
    sso = f"https://sso-{tag}.example.com"
    derived = f"com.example.sso-{tag}"

    # ── Phase 1: derived from the issuer ──────────────────────────────
    app = create_oauth_app(
        client, su, issuer=f"{sso}:8443/realms/x", api_base_url=f"https://api-{tag}.example.org"
    )
    assert app["default_service_uri"] == derived
    got = client.get(f"{ADMIN_OAUTH_APPS_URL}/{app['id']}", headers=su).json()
    assert got["default_service_uri"] == derived
    listed = client.get(ADMIN_OAUTH_APPS_URL, headers=su).json()["data"]
    assert next(a for a in listed if a["id"] == app["id"])["default_service_uri"] == derived
    _, uh = create_random_user_with_headers(client)
    public = client.get(OAUTH_APPS_URL, headers=uh).json()["data"]
    assert next(a for a in public if a["id"] == app["id"])["default_service_uri"] == derived

    # ── Phase 2: null / "" → derived from api_base_url, then match_uris ─
    from_api = create_oauth_app(
        client, su, default_service_uri=None, api_base_url=f"https://erp-{tag}.example.org/api"
    )
    assert from_api["default_service_uri"] == f"org.example.erp-{tag}"
    from_match = create_oauth_app(
        client,
        su,
        default_service_uri="",
        api_base_url="http://host.docker.internal:9055",
        match_uris=["http://localhost:8069", f"https://do-{tag}.example.net"],
    )
    assert from_match["default_service_uri"] == f"net.example.do-{tag}"

    # ── Phase 3: no usable host → local.<slug> ────────────────────────
    local = create_oauth_app(
        client, su, name=f"Local ERP {tag} (demo)", api_base_url="http://localhost:8069"
    )
    assert local["default_service_uri"] == f"local.local-erp-{tag}-demo"

    # ── Phase 4: same derived host → -2, -3 ───────────────────────────
    second = create_oauth_app(client, su, issuer=sso)
    third = create_oauth_app(client, su, api_base_url=f"{sso}/api")
    assert second["default_service_uri"] == f"{derived}-2"
    assert third["default_service_uri"] == f"{derived}-3"

    # ── Phase 5: explicit value stored lowercased ─────────────────────
    explicit = create_oauth_app(
        client, su, issuer=sso, default_service_uri=f"  Com.Example.Custom-{tag} "
    )
    assert explicit["default_service_uri"] == f"com.example.custom-{tag}"

    # ── Phase 6: explicit clash → 409, nothing created ────────────────
    for taken in (derived, f"{derived}-2", f"COM.example.custom-{tag}"):
        name = f"clash-{uuid.uuid4().hex[:8]}"
        r = client.post(
            ADMIN_OAUTH_APPS_URL,
            headers=su,
            json=oauth_app_payload(name=name, default_service_uri=taken),
        )
        assert r.status_code == 409, (taken, r.text)
        detail = r.json()["detail"]
        assert detail["code"] == "oauth_app_service_uri_taken"
        assert taken.lower() in detail["message"]
        names = [a["name"] for a in client.get(ADMIN_OAUTH_APPS_URL, headers=su).json()["data"]]
        assert name not in names

    # ── Phase 7: invalid explicit value → 422 ─────────────────────────
    for bad in ("single", "https://do.example.com", "com.example.", "com.exa mple", "a." + "b" * 254):
        r = client.post(
            ADMIN_OAUTH_APPS_URL, headers=su, json=oauth_app_payload(default_service_uri=bad)
        )
        assert r.status_code == 422, (bad, r.text)
        assert "reverse-domain id" in r.text


def test_default_service_uri_update_rules(
    client: TestClient, superuser_token_headers
) -> None:
    """
    1. PATCH null or omitting the field → unchanged
    2. Editing issuer / api_base_url / match_uris never re-derives it
    3. PATCH "" → 422 "must not be blank"; an invalid value → 422; unchanged
    4. PATCH a value another app holds → 409 oauth_app_service_uri_taken
    5. PATCH its own value (any case) → 200, unchanged
    6. PATCH a new value → stored lowercased; the old one is free again
    """
    su = superuser_token_headers
    tag = uuid.uuid4().hex[:8]
    app = create_oauth_app(client, su, issuer=f"https://sso-{tag}.example.com")
    original = f"com.example.sso-{tag}"
    other = create_oauth_app(client, su, default_service_uri=f"com.example.other-{tag}")
    url = f"{ADMIN_OAUTH_APPS_URL}/{app['id']}"

    def current() -> str:
        return client.get(url, headers=su).json()["default_service_uri"]

    # ── Phase 1: null / omitted → unchanged ───────────────────────────
    assert update_oauth_app(client, su, app["id"], default_service_uri=None)[
        "default_service_uri"
    ] == original
    assert update_oauth_app(client, su, app["id"], description="x")["default_service_uri"] == original

    # ── Phase 2: endpoint edits never re-derive ───────────────────────
    moved = update_oauth_app(
        client,
        su,
        app["id"],
        issuer=f"https://login-{tag}.example.org",
        api_base_url=f"https://api-{tag}.example.org",
        match_uris=[],
    )
    assert moved["issuer"] == f"https://login-{tag}.example.org"
    assert moved["default_service_uri"] == original

    # ── Phase 3: blank / invalid → 422 ────────────────────────────────
    for bad, message in (
        ("", "must not be blank"),
        ("   ", "must not be blank"),
        ("single", "reverse-domain id"),
        ("https://do.example.com", "reverse-domain id"),
    ):
        r = client.patch(url, headers=su, json={"default_service_uri": bad})
        assert r.status_code == 422, (bad, r.text)
        assert message in r.text
    assert current() == original

    # ── Phase 4: clash → 409 ──────────────────────────────────────────
    r = client.patch(url, headers=su, json={"default_service_uri": other["default_service_uri"]})
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "oauth_app_service_uri_taken"
    assert current() == original

    # ── Phase 5: own value → no-op ────────────────────────────────────
    assert update_oauth_app(client, su, app["id"], default_service_uri=original.upper())[
        "default_service_uri"
    ] == original

    # ── Phase 6: a new value, then the old one is free ────────────────
    renamed = update_oauth_app(
        client, su, app["id"], default_service_uri=f" COM.Example.Renamed-{tag}"
    )
    assert renamed["default_service_uri"] == f"com.example.renamed-{tag}"
    assert current() == f"com.example.renamed-{tag}"
    reuse = create_oauth_app(client, su, default_service_uri=original)
    assert reuse["default_service_uri"] == original
