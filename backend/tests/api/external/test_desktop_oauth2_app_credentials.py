"""Desktop ``oauth2_app`` credentials — create / list status + ETag / materialize / token.

Plan: docs/plans/oauth2_app_credentials_plan.md §1.9, §4.1, §7 (D-4). The
Desktop session comes from the real PKCE consent flow; the provider is the
recording fake of ``tests/utils/oauth_app.py``; Google is switched off.
"""
import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from tests.stubs.socketio_stub import StubSocketIOConnector
from tests.utils.desktop_credentials import (
    DESKTOP_CREDENTIALS_URL,
    MATERIALIZE_URL,
    desktop_session,
    list_desktop_credentials,
)
from tests.utils.oauth_app import (
    AUTHORIZE_URL,
    GRANT_ACCESS,
    GRANT_REFRESH,
    create_oauth_app,
    fake_provider,
    google_unconfigured,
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
