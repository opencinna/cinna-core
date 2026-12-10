"""Desktop ``oauth2_app`` credentials — create / list status + ETag / materialize / token.

Plan: docs/plans/oauth2_app_credentials_plan.md §1.9, §4.1, §7 (D-4). The
Desktop session comes from the real PKCE consent flow; the provider is the
recording fake of ``tests/utils/oauth_app.py``; Google is switched off.
"""
import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from app.models import Credential
from tests.stubs.socketio_stub import StubSocketIOConnector
from tests.utils.desktop_credentials import (
    DESKTOP_CREDENTIALS_URL,
    MATERIALIZE_URL,
    create_credential_via_api,
    desktop_session,
    list_desktop_credentials,
)
from tests.utils.oauth_app import (
    AUTHORIZE_URL,
    GRANT_ACCESS,
    GRANT_REFRESH,
    create_oauth2_app_credential,
    create_oauth_app,
    fake_provider,
    google_unconfigured,
    odoo_token_response,
    odoo_userinfo,
    post_oauth_callback,
    query_of,
    update_oauth_app,
)
from tests.utils.user import create_random_user_with_headers

OAUTH_URL = f"{DESKTOP_CREDENTIALS_URL}/oauth"
WHITELIST = {
    "access_token", "token_type", "expires_at", "scope", "granted_user_email",
    "granted_user_name", "api_base_url", "agent_params", "oauth_app_name", "identity",
}


@pytest.fixture(autouse=True)
def patch_external_services():
    """Override the conftest fixture: keep the REAL credential refresh, Google OFF."""
    with (
        patch("app.services.events.event_service.socketio_connector", StubSocketIOConnector()),
        google_unconfigured(),
    ):
        yield


def _create(client, dh, app_id=None, **extra):
    body = {"type": "oauth2_app", **extra}
    if app_id is not None:
        body["oauth_app_id"] = app_id
    return client.post(OAUTH_URL, headers=dh, json=body)


def _item(response, cid) -> dict:
    assert response.status_code == 200, response.text
    return next(i for i in response.json()["items"] if i["id"] == cid)


def _ready(client, dh, app_id) -> str:
    r = _create(client, dh, app_id)
    assert r.status_code == 201, r.text
    cb = post_oauth_callback(client, query_of(r.json()["authorization_url"])["state"][0])
    assert cb.status_code == 200, cb.text
    assert cb.json()["origin"] == "desktop"
    return r.json()["credential_id"]


def test_create_validates_the_app_and_returns_its_authorization_url(
    client: TestClient, superuser_token_headers
) -> None:
    """
    1. No app → 422 oauth_app_required; unknown → 422 oauth_app_not_found;
       disabled → 409 oauth_app_disabled
    2. Valid app → 201: the app's authorization endpoint, PKCE, desktop. state;
       default name is the app's name; the credential points at the app
    """
    su = superuser_token_headers
    app = create_oauth_app(client, su)
    disabled = create_oauth_app(client, su, enabled=False)
    _, uh = create_random_user_with_headers(client)
    dh, _ = desktop_session(client, uh)

    for app_id, status, code in (
        (None, 422, "oauth_app_required"),
        (str(uuid.uuid4()), 422, "oauth_app_not_found"),
        (disabled["id"], 409, "oauth_app_disabled"),
    ):
        r = _create(client, dh, app_id)
        assert r.status_code == status, (app_id, r.text)
        assert r.json()["detail"]["code"] == code

    r = _create(client, dh, app["id"])
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["authorization_url"].split("?")[0] == AUTHORIZE_URL
    q = query_of(body["authorization_url"])
    assert q["state"][0].startswith("desktop.")
    assert q["code_challenge_method"] == ["S256"]

    creds = client.get(f"{settings.API_V1_STR}/credentials/", headers=uh).json()["data"]
    cred = next(c for c in creds if c["id"] == body["credential_id"])
    assert cred["type"] == "oauth2_app"
    assert cred["oauth_app_id"] == app["id"]
    assert cred["name"] == app["name"]


def test_list_status_pending_ready_app_disabled_and_etag_moves(
    client: TestClient, superuser_token_headers
) -> None:
    """
    1. pending_authorization → callback → ready (+ granted email), ETag changes
    2. Admin disables the app → app_disabled, ETag changes (old ETag → 200)
    3. Re-enabling → ready again; tokens never listed
    """
    su = superuser_token_headers
    app = create_oauth_app(client, su)
    _, uh = create_random_user_with_headers(client)
    dh, _ = desktop_session(client, uh)

    with fake_provider() as fake:
        r = _create(client, dh, app["id"])
        cid = r.json()["credential_id"]
        first = list_desktop_credentials(client, dh)
        item = _item(first, cid)
        assert item["oauth_status"] == "pending_authorization"
        assert item["granted_user_email"] is None

        cb = post_oauth_callback(client, query_of(r.json()["authorization_url"])["state"][0])
        assert cb.status_code == 200, cb.text
        assert len(fake.token_calls("authorization_code")) == 1

    second = list_desktop_credentials(client, dh)
    item = _item(second, cid)
    assert item["oauth_status"] == "ready"
    assert item["granted_user_email"] == "jane.doe@example.com"
    etag_ready = second.headers["etag"]
    assert etag_ready != first.headers["etag"]
    assert list_desktop_credentials(client, dh, etag=etag_ready).status_code == 304

    update_oauth_app(client, su, app["id"], enabled=False)
    third = list_desktop_credentials(client, dh)
    assert _item(third, cid)["oauth_status"] == "app_disabled"
    assert third.headers["etag"] != etag_ready
    assert list_desktop_credentials(client, dh, etag=etag_ready).status_code == 200

    update_oauth_app(client, su, app["id"], enabled=True)
    assert _item(list_desktop_credentials(client, dh), cid)["oauth_status"] == "ready"

    for resp in (first, second, third):
        assert GRANT_ACCESS not in resp.text and GRANT_REFRESH not in resp.text


def test_admin_edit_of_app_fields_moves_list_etag_and_item_revision(
    client: TestClient, superuser_token_headers
) -> None:
    """Seam S2: PATCH of ``api_base_url`` changes the list ETag and the item
    revision (Desktop re-fetches a payload only when ``revision`` changes)."""
    su = superuser_token_headers
    app = create_oauth_app(client, su)
    _, uh = create_random_user_with_headers(client)
    dh, _ = desktop_session(client, uh)

    with fake_provider():
        cid = _ready(client, dh, app["id"])

    before = list_desktop_credentials(client, dh)
    rev_before = _item(before, cid)["revision"]
    etag_before = before.headers["etag"]
    assert list_desktop_credentials(client, dh, etag=etag_before).status_code == 304

    update_oauth_app(client, su, app["id"], api_base_url="http://new-host:9055")

    after = list_desktop_credentials(client, dh, etag=etag_before)
    assert after.status_code == 200
    assert after.headers["etag"] != etag_before
    assert _item(after, cid)["revision"] != rev_before


def test_materialize_and_token_refuse_a_disabled_app(
    client: TestClient, superuser_token_headers
) -> None:
    """
    1. Ready credential materializes with whitelisted fields incl. app fields
    2. App disabled → materialize refusal oauth_app_disabled, access-token 409,
       reauthorize 409 — all without provider calls
    """
    su = superuser_token_headers
    app = create_oauth_app(client, su)
    _, uh = create_random_user_with_headers(client)
    dh, _ = desktop_session(client, uh)

    with fake_provider() as fake:
        cid = _ready(client, dh, app["id"])

        ok = client.post(MATERIALIZE_URL, headers=dh, json={"credential_ids": [cid]})
        assert ok.status_code == 200, ok.text
        assert ok.json()["refused"] == []
        data = next(i for i in ok.json()["items"] if i["id"] == cid)["entry"]["credential_data"]
        assert set(data) <= WHITELIST, set(data) - WHITELIST
        assert data["access_token"] == GRANT_ACCESS
        assert data["oauth_app_name"] == app["name"]
        assert data["api_base_url"] == app["api_base_url"]
        assert GRANT_REFRESH not in ok.text and "refresh_token" not in ok.text

        calls = len(fake.requests)
        update_oauth_app(client, su, app["id"], enabled=False)

        refused = client.post(MATERIALIZE_URL, headers=dh, json={"credential_ids": [cid]})
        token = client.post(f"{DESKTOP_CREDENTIALS_URL}/{cid}/access-token", headers=dh, json={})
        reauth = client.post(f"{DESKTOP_CREDENTIALS_URL}/{cid}/oauth/authorize", headers=dh)
        assert len(fake.requests) == calls

    assert refused.status_code == 200, refused.text
    assert refused.json()["items"] == []
    assert {r["id"]: r["reason"] for r in refused.json()["refused"]} == {cid: "oauth_app_disabled"}
    assert GRANT_ACCESS not in refused.text

    for r in (token, reauth):
        assert r.status_code == 409, (r.request.url, r.text)
        assert r.json()["detail"]["code"] == "oauth_app_disabled"


# ── Reauthorize with an app choice / list app facts ──────────────────────────

UNKNOWN_ID = "00000000-0000-4000-8000-000000000001"


def _appless(client, uh, su, db) -> str:
    """An owned oauth2_app record with no application, like a bundle placeholder
    or CLI draft (no API creates one: the column is cleared directly)."""
    app = create_oauth_app(client, su)
    cid = create_oauth2_app_credential(client, uh, app["id"])["id"]
    row = db.get(Credential, uuid.UUID(cid))
    row.oauth_app_id = None
    db.add(row)
    db.commit()
    return cid


def _reauth(client, dh, cid, body=None):
    return client.post(f"{DESKTOP_CREDENTIALS_URL}/{cid}/oauth/authorize", headers=dh, json=body)


def test_authorize_without_app_needs_a_body_and_validates_the_choice(
    client: TestClient, superuser_token_headers, db: Session
) -> None:
    """
    1. appless record: no body / {} → 422 oauth_app_required
    2. unknown id → 422 oauth_app_not_found; malformed id → 422 (validation)
    3. valid app → 200, app stored on the record (list shows it), URL points at it
    """
    su = superuser_token_headers
    app = create_oauth_app(client, su)
    _, uh = create_random_user_with_headers(client)
    dh, _ = desktop_session(client, uh)
    cid = _appless(client, uh, su, db)

    with fake_provider():
        for body in (None, {}):
            r = _reauth(client, dh, cid, body)
            assert r.status_code == 422, r.text
            assert r.json()["detail"]["code"] == "oauth_app_required"

        r = _reauth(client, dh, cid, {"oauth_app_id": UNKNOWN_ID})
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"] == "oauth_app_not_found"

        # A malformed id is rejected by request validation (list-shaped detail,
        # not the {"code"} object the contract note describes).
        r = _reauth(client, dh, cid, {"oauth_app_id": "not-a-uuid"})
        assert r.status_code == 422, r.text

        r = _reauth(client, dh, cid, {"oauth_app_id": app["id"]})
        assert r.status_code == 200, r.text
        assert r.json()["authorization_url"].startswith(AUTHORIZE_URL)
        item = _item(list_desktop_credentials(client, dh), cid)
        assert item["oauth_app_id"] == app["id"]
        assert item["oauth_app_name"] == app["name"]


def test_authorize_choosing_a_disabled_app_is_409_and_leaves_the_record_appless(
    client: TestClient, superuser_token_headers, db: Session
) -> None:
    su = superuser_token_headers
    disabled = create_oauth_app(client, su, enabled=False)
    _, uh = create_random_user_with_headers(client)
    dh, _ = desktop_session(client, uh)
    cid = _appless(client, uh, su, db)

    with fake_provider():
        r = _reauth(client, dh, cid, {"oauth_app_id": disabled["id"]})
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["code"] == "oauth_app_disabled"
    assert _item(list_desktop_credentials(client, dh), cid)["oauth_app_id"] is None


def test_authorize_with_an_app_same_is_noop_different_depends_on_stored_token(
    client: TestClient, superuser_token_headers
) -> None:
    """
    1. Pending record (no token): same id → 200 no-op; another id → app replaced
    2. After the callback stored a token: another id → 422 oauth_app_mismatch,
       the same id → 200; the app on the record is unchanged
    """
    su = superuser_token_headers
    first = create_oauth_app(client, su)
    second = create_oauth_app(client, su)
    _, uh = create_random_user_with_headers(client)
    dh, _ = desktop_session(client, uh)

    with fake_provider():
        r = _create(client, dh, first["id"])
        cid = r.json()["credential_id"]

        assert _reauth(client, dh, cid, {"oauth_app_id": first["id"]}).status_code == 200
        assert _item(list_desktop_credentials(client, dh), cid)["oauth_app_id"] == first["id"]

        r = _reauth(client, dh, cid, {"oauth_app_id": second["id"]})
        assert r.status_code == 200, r.text
        assert _item(list_desktop_credentials(client, dh), cid)["oauth_app_id"] == second["id"]

        r = _reauth(client, dh, cid, {"oauth_app_id": second["id"]})
        cb = post_oauth_callback(client, query_of(r.json()["authorization_url"])["state"][0])
        assert cb.status_code == 200, cb.text

        r = _reauth(client, dh, cid, {"oauth_app_id": first["id"]})
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"] == "oauth_app_mismatch"
        assert _reauth(client, dh, cid, {"oauth_app_id": second["id"]}).status_code == 200
        assert _item(list_desktop_credentials(client, dh), cid)["oauth_app_id"] == second["id"]


def test_authorize_body_is_ignored_for_google_credentials(
    client: TestClient, superuser_token_headers
) -> None:
    """A non-oauth2_app type never inspects the body (no app validation error)."""
    _, uh = create_random_user_with_headers(client)
    dh, _ = desktop_session(client, uh)
    cid = create_credential_via_api(
        client, uh, "gmail_oauth", {}, name="g-cred"
    )["id"]
    r = _reauth(client, dh, cid, {"oauth_app_id": UNKNOWN_ID})
    # Google is unconfigured here: the failure is the Google one, not an app one.
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "oauth_not_configured"


def test_list_exposes_app_id_name_and_granted_user_name(
    client: TestClient, superuser_token_headers, db: Session
) -> None:
    """
    1. Appless oauth2_app: oauth_app_id / oauth_app_name / granted_user_name null
    2. Pending with app: id + name set, granted_user_name still null
    3. After the callback: granted_user_name is the provider's userinfo name
    4. A non-oauth2_app credential carries null for all three
    """
    su = superuser_token_headers
    app = create_oauth_app(client, su)
    _, uh = create_random_user_with_headers(client)
    dh, _ = desktop_session(client, uh)
    appless = _appless(client, uh, su, db)
    plain = create_credential_via_api(
        client, uh, "api_token", {"api_token_type": "bearer", "api_token_template": "Authorization: Bearer {TOKEN}", "api_token": "sk-test"}
    )["id"]

    with fake_provider():
        cid = _create(client, dh, app["id"]).json()["credential_id"]
        items = list_desktop_credentials(client, dh)
        for key in ("oauth_app_id", "oauth_app_name", "granted_user_name"):
            assert _item(items, appless)[key] is None
            assert _item(items, plain)[key] is None
        pending = _item(items, cid)
        assert pending["oauth_app_id"] == app["id"]
        assert pending["oauth_app_name"] == app["name"]
        assert pending["granted_user_name"] is None

        r = _reauth(client, dh, cid)
        cb = post_oauth_callback(client, query_of(r.json()["authorization_url"])["state"][0])
        assert cb.status_code == 200, cb.text

    granted = _item(list_desktop_credentials(client, dh), cid)
    assert granted["granted_user_name"] == odoo_userinfo()["name"]
    assert granted["oauth_app_name"] == app["name"]


def test_invalid_client_stored_error_reaches_the_desktop_with_message_and_retry_after(
    client: TestClient, superuser_token_headers
) -> None:
    """A rejected client secret surfaces as 502 provider_error with the admin
    message verbatim and a Retry-After header."""
    app = create_oauth_app(client, superuser_token_headers)
    _, uh = create_random_user_with_headers(client)
    dh, _ = desktop_session(client, uh)

    with fake_provider() as fake:
        fake.code_answer = (200, odoo_token_response(expires_in=-30))
        cid = _ready(client, dh, app["id"])
        fake.refresh_answer = (401, {"error": "invalid_client"})
        first = client.post(f"{DESKTOP_CREDENTIALS_URL}/{cid}/access-token", headers=dh, json={})
        second = client.post(f"{DESKTOP_CREDENTIALS_URL}/{cid}/access-token", headers=dh, json={})

    for r in (first, second):
        assert r.status_code == 502, r.text
        assert r.headers.get("retry-after")
        assert r.json()["detail"]["code"] == "provider_error"
        assert r.json()["detail"]["message"] == (
            f"{app['name']} rejected the OAuth application's client credentials "
            "(invalid_client). An administrator must check the OAuth application's "
            "client credentials."
        )


# ── Default Service URI (docs/plans/oauth_app_default_service_uri_plan.md §3, D6)


def _service_uri(client, uh, cid) -> str | None:
    r = client.get(f"{settings.API_V1_STR}/credentials/{cid}", headers=uh)
    assert r.status_code == 200, r.text
    return r.json()["service_uri"]


def test_desktop_create_fills_the_default_and_reuses_the_pending_row(
    client: TestClient, superuser_token_headers
) -> None:
    """
    1. Desktop create with no service_uri → the record carries the app's default
    2. A repeat create with no service_uri returns the same pending record
       (no duplicate); so does one naming the default explicitly
    3. A create with an explicit other slot is a separate record that keeps it
    """
    su = superuser_token_headers
    tag = uuid.uuid4().hex[:8]
    app = create_oauth_app(client, su, api_base_url=f"https://do-{tag}.example.com")
    default = app["default_service_uri"]
    _, uh = create_random_user_with_headers(client)
    dh, _ = desktop_session(client, uh)

    with fake_provider():
        r = _create(client, dh, app["id"], service_uri=None)
        assert r.status_code == 201, r.text
        cid = r.json()["credential_id"]
        assert _service_uri(client, uh, cid) == default

        for extra in ({}, {"service_uri": None}, {"service_uri": default}):
            again = _create(client, dh, app["id"], **extra)
            assert again.status_code == 201, (extra, again.text)
            assert again.json()["credential_id"] == cid, extra

        custom_slot = f"https://custom-{tag}.example.com"
        r = _create(client, dh, app["id"], service_uri=custom_slot)
        assert r.status_code == 201, r.text
        assert r.json()["credential_id"] != cid
        assert _service_uri(client, uh, r.json()["credential_id"]) == custom_slot

    owned = [
        c for c in client.get(f"{settings.API_V1_STR}/credentials/", headers=uh).json()["data"]
        if c["type"] == "oauth2_app"
    ]
    assert sorted(c["service_uri"] for c in owned) == sorted([default, custom_slot])


def test_desktop_reauthorize_fills_or_follows_the_app_default(
    client: TestClient, superuser_token_headers, db: Session
) -> None:
    """
    1. An appless record with an empty slot (CLI draft shape): reauthorize
       choosing an app → the app is stored and the slot takes its default
    2. A pending record on app A's default: reauthorize choosing app B → the
       slot follows to B's default
    3. A pending record with a customised slot: reauthorize choosing app B →
       the slot is kept
    """
    su = superuser_token_headers
    tag = uuid.uuid4().hex[:8]
    app_a = create_oauth_app(client, su, api_base_url=f"https://a-{tag}.example.com")
    app_b = create_oauth_app(client, su, api_base_url=f"https://b-{tag}.example.com")
    _, uh = create_random_user_with_headers(client)
    dh, _ = desktop_session(client, uh)

    # A CLI draft has no app and no slot; no API makes one for this user.
    draft = _appless(client, uh, su, db)
    row = db.get(Credential, uuid.UUID(draft))
    row.service_uri = None
    db.add(row)
    db.commit()
    assert _service_uri(client, uh, draft) is None

    with fake_provider():
        # ── Phase 1: appless draft → filled ───────────────────────────
        r = _reauth(client, dh, draft, {"oauth_app_id": app_a["id"]})
        assert r.status_code == 200, r.text
        assert _item(list_desktop_credentials(client, dh), draft)["oauth_app_id"] == app_a["id"]
        assert _service_uri(client, uh, draft) == app_a["default_service_uri"]

        # ── Phase 2: slot on A's default follows a switch to B ────────
        r = _reauth(client, dh, draft, {"oauth_app_id": app_b["id"]})
        assert r.status_code == 200, r.text
        assert _item(list_desktop_credentials(client, dh), draft)["oauth_app_id"] == app_b["id"]
        assert _service_uri(client, uh, draft) == app_b["default_service_uri"]

        # ── Phase 3: a customised slot is kept on a switch ────────────
        custom_slot = f"https://custom-{tag}.example.com"
        r = _create(client, dh, app_a["id"], service_uri=custom_slot)
        assert r.status_code == 201, r.text
        custom = r.json()["credential_id"]
        r = _reauth(client, dh, custom, {"oauth_app_id": app_b["id"]})
        assert r.status_code == 200, r.text
        assert _item(list_desktop_credentials(client, dh), custom)["oauth_app_id"] == app_b["id"]
        assert _service_uri(client, uh, custom) == custom_slot
