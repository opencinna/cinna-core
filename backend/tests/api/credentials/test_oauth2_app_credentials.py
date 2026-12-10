"""``oauth2_app`` credentials: create, authorize (PKCE), callback, metadata, update.

Plan: docs/plans/oauth2_app_credentials_plan.md §1.5–1.8, §4.1 (D-1, D-1b,
D-4, D-6, D-7). The provider is the recording fake of
``tests/utils/oauth_app.py`` (Odoo payloads); Google is switched off so the app
path is proven independent of it.
"""
import base64
import uuid
from urllib.parse import quote_plus

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from tests.utils.credential import get_credential, get_credential_with_data
from tests.utils.oauth_app import (
    AUTHORIZE_URL,
    CLIENT_ID,
    CLIENT_SECRET,
    GRANT_ACCESS,
    GRANT_REFRESH,
    TOKEN_URL,
    USERINFO_URL,
    authorize_and_callback,
    authorize_oauth2_app,
    create_oauth2_app_credential,
    create_oauth_app,
    fake_provider,
    get_oauth_metadata,
    google_unconfigured,
    odoo_userinfo,
    post_oauth_callback,
    query_of,
    s256,
    update_oauth_app,
)
from tests.utils.user import create_random_user_with_headers

API = settings.API_V1_STR


@pytest.fixture(autouse=True)
def _google_off():
    with google_unconfigured():
        yield


def _create_raw(client, headers, credential_data):
    return client.post(
        f"{API}/credentials/",
        headers=headers,
        json={"name": "odoo", "type": "oauth2_app", "credential_data": credential_data},
    )


# ── Create ───────────────────────────────────────────────────────────────────


def test_create_moves_app_id_to_column_and_drops_posted_tokens(
    client: TestClient, superuser_token_headers
) -> None:
    """
    1. credential_data.oauth_app_id → top-level CredentialPublic.oauth_app_id
    2. Posted token keys are dropped: metadata is pending, with-data has none
    3. with-data echoes oauth_app_id inside credential_data
    4. Metadata names the app and reports pending_authorization
    """
    app = create_oauth_app(client, superuser_token_headers)
    _, uh = create_random_user_with_headers(client)
    cred = create_oauth2_app_credential(
        client, uh, app["id"],
        credential_data={
            "access_token": "injected-access",
            "refresh_token": "injected-refresh",
            "expires_at": 4_000_000_000,
            "identity": {"sub": "evil"},
        },
    )
    assert cred["type"] == "oauth2_app"
    assert cred["oauth_app_id"] == app["id"]
    assert get_credential(client, uh, cred["id"])["oauth_app_id"] == app["id"]

    data = get_credential_with_data(client, uh, cred["id"])["credential_data"]
    assert data == {"oauth_app_id": app["id"]}

    meta = get_oauth_metadata(client, uh, cred["id"])
    assert meta["status"] == "pending_authorization"
    assert meta["user_email"] is None and meta["identity"] is None
    assert meta["oauth_app"] == {"id": app["id"], "name": app["name"], "enabled": True}


def test_create_refuses_missing_unknown_and_disabled_apps(
    client: TestClient, superuser_token_headers
) -> None:
    disabled = create_oauth_app(client, superuser_token_headers, enabled=False)
    _, uh = create_random_user_with_headers(client)

    for data, code in (
        ({}, "oauth_app_required"),
        ({"oauth_app_id": None}, "oauth_app_required"),
        ({"oauth_app_id": str(uuid.uuid4())}, "oauth_app_not_found"),
        ({"oauth_app_id": "not-a-uuid"}, "oauth_app_not_found"),
        ({"oauth_app_id": disabled["id"]}, "oauth_app_disabled"),
    ):
        r = _create_raw(client, uh, data)
        assert r.status_code == 422, (data, r.text)
        assert r.json()["detail"]["code"] == code, data
        assert r.json()["detail"]["message"]

    listed = client.get(f"{API}/credentials/", headers=uh).json()["data"]
    assert [c for c in listed if c["type"] == "oauth2_app"] == []


# ── Authorize ────────────────────────────────────────────────────────────────


def test_authorize_url_carries_app_params_and_pkce_challenge_of_the_sent_verifier(
    client: TestClient, superuser_token_headers
) -> None:
    """
    1. URL is the app's authorization endpoint with client_id, redirect_uri,
       scope, state, code_challenge (S256), response_type=code; no Google params
    2. Works with Google OAuth unconfigured (module fixture)
    3. The callback's token request sends the verifier whose S256 is the challenge
    """
    app = create_oauth_app(client, superuser_token_headers, scopes="all")
    _, uh = create_random_user_with_headers(client)
    cred = create_oauth2_app_credential(client, uh, app["id"])

    with fake_provider() as fake:
        body = authorize_oauth2_app(client, uh, cred["id"])
        url = body["authorization_url"]
        assert url.split("?")[0] == AUTHORIZE_URL
        q = query_of(url)
        assert q["response_type"] == ["code"]
        assert q["client_id"] == [CLIENT_ID]
        assert q["redirect_uri"] == [settings.GOOGLE_CREDENTIALS_REDIRECT_URI]
        assert q["scope"] == ["all"]
        assert q["state"] == [body["state"]]
        assert q["code_challenge_method"] == ["S256"]
        for google_only in ("access_type", "prompt"):
            assert google_only not in q
        assert fake.requests == []  # authorize itself never calls the provider

        r = post_oauth_callback(client, body["state"])
        assert r.status_code == 200, r.text

    (token_call,) = fake.token_calls("authorization_code")
    assert s256(token_call.form["code_verifier"]) == q["code_challenge"][0]


def test_authorize_without_pkce_sends_no_challenge_and_no_verifier(
    client: TestClient, superuser_token_headers
) -> None:
    app = create_oauth_app(client, superuser_token_headers, use_pkce=False)
    _, uh = create_random_user_with_headers(client)
    cred = create_oauth2_app_credential(client, uh, app["id"])

    with fake_provider() as fake:
        flow = authorize_and_callback(client, uh, cred["id"], provider=fake)
    q = query_of(flow["authorize"]["authorization_url"])
    assert "code_challenge" not in q and "code_challenge_method" not in q
    (token_call,) = fake.token_calls()
    assert "code_verifier" not in token_call.form


# ── Callback ─────────────────────────────────────────────────────────────────


def _basic(client_id: str, secret: str) -> str:
    raw = f"{quote_plus(client_id, safe='')}:{quote_plus(secret, safe='')}"
    return "Basic " + base64.b64encode(raw.encode()).decode()


@pytest.mark.parametrize("method", ["client_secret_basic", "client_secret_post", "none"])
def test_callback_token_request_and_client_auth_per_method(
    client: TestClient, superuser_token_headers, method: str
) -> None:
    """
    1. Token request: code, code_verifier, redirect_uri, grant_type=authorization_code
    2. Client auth: basic header / id+secret in the body / id only
    3. Userinfo is called with the new access token as Bearer
    4. Callback names the provider; credential becomes ready with identity
    """
    over = {"token_endpoint_auth_method": method}
    if method == "none":
        over["client_secret"] = None
    app = create_oauth_app(client, superuser_token_headers, **over)
    _, uh = create_random_user_with_headers(client)
    cred = create_oauth2_app_credential(client, uh, app["id"])

    with fake_provider() as fake:
        flow = authorize_and_callback(client, uh, cred["id"], provider=fake, code="code-123")

    callback = flow["callback"]
    assert callback["credential_id"] == cred["id"]
    assert callback["provider_name"] == app["name"]
    assert callback["origin"] == "web"

    (token_call,) = fake.token_calls()
    assert token_call.url == TOKEN_URL
    form = token_call.form
    assert form["code"] == "code-123"
    assert form["grant_type"] == "authorization_code"
    assert form["redirect_uri"] == settings.GOOGLE_CREDENTIALS_REDIRECT_URI
    assert form["code_verifier"]
    if method == "client_secret_basic":
        assert token_call.headers["authorization"] == _basic(CLIENT_ID, CLIENT_SECRET)
        assert "client_id" not in form and "client_secret" not in form
    elif method == "client_secret_post":
        assert "authorization" not in token_call.headers
        assert form["client_id"] == CLIENT_ID and form["client_secret"] == CLIENT_SECRET
    else:
        assert "authorization" not in token_call.headers
        assert form["client_id"] == CLIENT_ID and "client_secret" not in form

    (userinfo_call,) = fake.userinfo_calls
    assert userinfo_call.url == USERINFO_URL
    assert userinfo_call.headers["authorization"] == f"Bearer {GRANT_ACCESS}"

    meta = get_oauth_metadata(client, uh, cred["id"])
    assert meta["status"] == "ready"
    assert meta["identity"] == odoo_userinfo()
    assert meta["user_email"] == "jane.doe@example.com"
    assert meta["user_name"] == "Jane Doe"
    assert meta["scopes"] == ["all"]
    assert meta["expires_at"] and meta["granted_at"]
    assert meta["needs_reauthorization"] is False
    assert meta["oauth_app"] == {"id": app["id"], "name": app["name"], "enabled": True}


def test_granted_email_falls_back_to_preferred_username(
    client: TestClient, superuser_token_headers
) -> None:
    app = create_oauth_app(client, superuser_token_headers)
    _, uh = create_random_user_with_headers(client)
    cred = create_oauth2_app_credential(client, uh, app["id"])

    with fake_provider() as fake:
        fake.userinfo_answer = (200, odoo_userinfo(email=None))
        authorize_and_callback(client, uh, cred["id"], provider=fake)

    meta = get_oauth_metadata(client, uh, cred["id"])
    assert meta["user_email"] == "jdoe"
    assert meta["identity"]["email"] is None
    assert meta["identity"]["company_name"] == "Example Co"


def test_app_without_userinfo_endpoint_stores_empty_identity(
    client: TestClient, superuser_token_headers
) -> None:
    app = create_oauth_app(client, superuser_token_headers, userinfo_endpoint=None)
    _, uh = create_random_user_with_headers(client)
    cred = create_oauth2_app_credential(client, uh, app["id"])

    with fake_provider() as fake:
        authorize_and_callback(client, uh, cred["id"], provider=fake)
    assert fake.userinfo_calls == []
    meta = get_oauth_metadata(client, uh, cred["id"])
    assert meta["status"] == "ready"
    assert meta["identity"] == {}
    assert meta["user_email"] is None


@pytest.mark.parametrize(
    "userinfo_answer",
    [
        (401, {"error": "invalid_token", "error_description": "The access token is invalid or expired."}),
        (200, ["not", "an", "object"]),
        (200, {"blob": "x" * 20_000}),
        httpx.ConnectError("connection refused"),
    ],
    ids=["401-invalid_token", "non-object", "over-16KiB", "network-error"],
)
def test_userinfo_failure_fails_the_callback_and_stores_nothing(
    client: TestClient, superuser_token_headers, userinfo_answer
) -> None:
    app = create_oauth_app(client, superuser_token_headers)
    _, uh = create_random_user_with_headers(client)
    cred = create_oauth2_app_credential(client, uh, app["id"])

    with fake_provider() as fake:
        fake.userinfo_answer = userinfo_answer
        state = authorize_oauth2_app(client, uh, cred["id"])["state"]
        r = post_oauth_callback(client, state)
        assert r.status_code == 400, r.text
        assert r.json()["detail"] == "Failed to fetch user info from the provider"
        # The state is burned; the user starts over.
        again = post_oauth_callback(client, state)
    assert again.status_code == 400
    assert again.json()["detail"] == "Invalid or expired state parameter"
    assert get_oauth_metadata(client, uh, cred["id"])["status"] == "pending_authorization"


def test_token_exchange_failure_is_the_plain_400(
    client: TestClient, superuser_token_headers
) -> None:
    app = create_oauth_app(client, superuser_token_headers)
    _, uh = create_random_user_with_headers(client)
    cred = create_oauth2_app_credential(client, uh, app["id"])

    with fake_provider() as fake:
        fake.code_answer = (400, {"error": "invalid_grant"})
        state = authorize_oauth2_app(client, uh, cred["id"])["state"]
        r = post_oauth_callback(client, state)
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == "Failed to exchange authorization code"
    assert fake.userinfo_calls == []
    assert get_oauth_metadata(client, uh, cred["id"])["status"] == "pending_authorization"


def test_state_issued_for_another_app_is_rejected(
    client: TestClient, superuser_token_headers
) -> None:
    """D-6: authorize with app A, switch the pending credential to app B,
    then the A state no longer completes."""
    app_a = create_oauth_app(client, superuser_token_headers)
    app_b = create_oauth_app(client, superuser_token_headers)
    _, uh = create_random_user_with_headers(client)
    cred = create_oauth2_app_credential(client, uh, app_a["id"])

    with fake_provider() as fake:
        state = authorize_oauth2_app(client, uh, cred["id"])["state"]
        r = client.put(
            f"{API}/credentials/{cred['id']}", headers=uh,
            json={"credential_data": {"oauth_app_id": app_b["id"]}},
        )
        assert r.status_code == 200, r.text
        assert r.json()["oauth_app_id"] == app_b["id"]
        cb = post_oauth_callback(client, state)
    assert cb.status_code == 400, cb.text
    assert cb.json()["detail"] == "Invalid or expired state parameter"
    assert fake.requests == []


# ── Metadata / with-data / update ────────────────────────────────────────────


def test_with_data_hides_tokens_and_update_keeps_the_grant(
    client: TestClient, superuser_token_headers
) -> None:
    """
    1. with-data: no access/refresh token, identity present, oauth_app_id echoed
    2. PUT name + posted tokens + a different oauth_app_id after the grant:
       tokens, identity and app are kept (the app change is ignored)
    """
    app = create_oauth_app(client, superuser_token_headers)
    other = create_oauth_app(client, superuser_token_headers)
    _, uh = create_random_user_with_headers(client)
    cred = create_oauth2_app_credential(client, uh, app["id"])
    with fake_provider() as fake:
        authorize_and_callback(client, uh, cred["id"], provider=fake)
    before = get_oauth_metadata(client, uh, cred["id"])

    wd = client.get(f"{API}/credentials/{cred['id']}/with-data", headers=uh)
    assert wd.status_code == 200, wd.text
    data = wd.json()["credential_data"]
    assert "access_token" not in data and "refresh_token" not in data
    assert GRANT_ACCESS not in wd.text and GRANT_REFRESH not in wd.text
    assert data["oauth_app_id"] == app["id"]
    assert data["identity"] == odoo_userinfo()
    assert data["granted_user_email"] == "jane.doe@example.com"

    r = client.put(
        f"{API}/credentials/{cred['id']}",
        headers=uh,
        json={
            "name": "Renamed Odoo",
            "credential_data": {
                **data,
                "oauth_app_id": other["id"],
                "access_token": "injected-access",
                "identity": {"sub": "evil"},
            },
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "Renamed Odoo"
    assert r.json()["oauth_app_id"] == app["id"]

    after = get_oauth_metadata(client, uh, cred["id"])
    assert after["status"] == "ready"
    assert after["identity"] == before["identity"]
    assert after["expires_at"] == before["expires_at"]
    assert after["oauth_app"]["id"] == app["id"]
    assert "injected-access" not in client.get(
        f"{API}/credentials/{cred['id']}/with-data", headers=uh
    ).text


def test_update_before_grant_switches_app_and_validates_it(
    client: TestClient, superuser_token_headers
) -> None:
    app = create_oauth_app(client, superuser_token_headers)
    other = create_oauth_app(client, superuser_token_headers)
    disabled = create_oauth_app(client, superuser_token_headers, enabled=False)
    _, uh = create_random_user_with_headers(client)
    cred = create_oauth2_app_credential(client, uh, app["id"])
    url = f"{API}/credentials/{cred['id']}"

    for bad, code in (
        (str(uuid.uuid4()), "oauth_app_not_found"),
        (disabled["id"], "oauth_app_disabled"),
    ):
        r = client.put(url, headers=uh, json={"credential_data": {"oauth_app_id": bad}})
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"] == code
    assert get_credential(client, uh, cred["id"])["oauth_app_id"] == app["id"]

    r = client.put(url, headers=uh, json={"credential_data": {"oauth_app_id": other["id"]}})
    assert r.status_code == 200, r.text
    assert r.json()["oauth_app_id"] == other["id"]
    assert get_oauth_metadata(client, uh, cred["id"])["oauth_app"]["id"] == other["id"]
    assert get_credential_with_data(client, uh, cred["id"])["credential_data"] == {
        "oauth_app_id": other["id"]
    }


# ── Disabled application ─────────────────────────────────────────────────────


def test_disabled_app_blocks_authorize_callback_and_manual_refresh(
    client: TestClient, superuser_token_headers
) -> None:
    """
    1. Authorized credential; a pending state for a re-authorization is issued
    2. Admin disables the app
    3. Metadata 200 with status app_disabled and oauth_app.enabled false
    4. Authorize 409, callback 409 (state consumed: a retry is 400), manual
       refresh 409 — all coded oauth_app_disabled, no provider call
    5. Re-enabling: metadata ready again
    """
    su = superuser_token_headers
    app = create_oauth_app(client, su)
    _, uh = create_random_user_with_headers(client)
    cred = create_oauth2_app_credential(client, uh, app["id"])

    with fake_provider() as fake:
        authorize_and_callback(client, uh, cred["id"], provider=fake)
        pending_state = authorize_oauth2_app(client, uh, cred["id"])["state"]
        calls_before = len(fake.requests)

        update_oauth_app(client, su, app["id"], enabled=False)

        meta = get_oauth_metadata(client, uh, cred["id"])
        assert meta["status"] == "app_disabled"
        assert meta["oauth_app"] == {"id": app["id"], "name": app["name"], "enabled": False}
        assert meta["identity"] == odoo_userinfo()

        authorize = client.post(f"{API}/credentials/{cred['id']}/oauth/authorize", headers=uh)
        callback = post_oauth_callback(client, pending_state)
        retry = post_oauth_callback(client, pending_state)
        refresh = client.post(f"{API}/credentials/{cred['id']}/oauth/refresh", headers=uh)

        assert len(fake.requests) == calls_before

    for r in (authorize, callback, refresh):
        assert r.status_code == 409, (r.request.url, r.text)
        assert r.json()["detail"]["code"] == "oauth_app_disabled"
        assert app["name"] in r.json()["detail"]["message"]
    assert retry.status_code == 400
    assert retry.json()["detail"] == "Invalid or expired state parameter"

    update_oauth_app(client, su, app["id"], enabled=True)
    assert get_oauth_metadata(client, uh, cred["id"])["status"] == "ready"


# ── Default Service URI fill (docs/plans/oauth_app_default_service_uri_plan.md D6)


def test_service_uri_takes_the_app_default_and_follows_an_app_switch(
    client: TestClient, superuser_token_headers
) -> None:
    """
    1. Create with an app and no service_uri → the app's default
    2. Create with an explicit service_uri → kept
    3. PUT another app on an ungranted credential whose slot is the old
       app's default → the slot follows to the new app's default
    4. PUT another app on a credential with a customised slot → kept
    5. PUT an empty slot together with an app pick → that app's default
    6. PUT clearing service_uri on an app-bound credential → default again
    7. PUT an explicit slot → kept
    """
    su = superuser_token_headers
    tag = uuid.uuid4().hex[:8]
    app_a = create_oauth_app(client, su, api_base_url=f"https://a-{tag}.example.com")
    app_b = create_oauth_app(client, su, api_base_url=f"https://b-{tag}.example.com")
    a_default, b_default = app_a["default_service_uri"], app_b["default_service_uri"]
    assert (a_default, b_default) == (f"com.example.a-{tag}", f"com.example.b-{tag}")
    _, uh = create_random_user_with_headers(client)

    def put(cid: str, **body) -> dict:
        r = client.put(f"{API}/credentials/{cid}", headers=uh, json=body)
        assert r.status_code == 200, r.text
        return r.json()

    # ── Phase 1: default on create ────────────────────────────────────
    follows = create_oauth2_app_credential(client, uh, app_a["id"])
    assert follows["service_uri"] == a_default
    assert get_credential(client, uh, follows["id"])["service_uri"] == a_default

    # ── Phase 2: explicit slot kept on create ─────────────────────────
    custom_slot = f"https://custom-{tag}.example.com/api"
    custom = create_oauth2_app_credential(client, uh, app_a["id"], service_uri=custom_slot)
    assert custom["service_uri"] == custom_slot

    # ── Phase 3: the default follows an app switch ────────────────────
    switched = put(follows["id"], credential_data={"oauth_app_id": app_b["id"]})
    assert switched["oauth_app_id"] == app_b["id"]
    assert switched["service_uri"] == b_default

    # ── Phase 4: a customised slot is kept on a switch ────────────────
    kept = put(custom["id"], credential_data={"oauth_app_id": app_b["id"]})
    assert kept["oauth_app_id"] == app_b["id"]
    assert kept["service_uri"] == custom_slot

    # ── Phase 5: empty slot + app pick → the picked app's default ─────
    picked = put(custom["id"], service_uri="", credential_data={"oauth_app_id": app_a["id"]})
    assert picked["oauth_app_id"] == app_a["id"]
    assert picked["service_uri"] == a_default

    # ── Phase 6: clearing the slot refills it (D6) ────────────────────
    assert put(follows["id"], service_uri="")["service_uri"] == b_default
    assert get_credential(client, uh, follows["id"])["service_uri"] == b_default

    # ── Phase 7: an explicit slot on PUT is kept ──────────────────────
    assert put(follows["id"], service_uri=custom_slot)["service_uri"] == custom_slot
    assert get_credential(client, uh, follows["id"])["service_uri"] == custom_slot
