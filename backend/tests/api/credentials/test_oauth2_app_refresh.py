"""``oauth2_app`` token refresh: env sync, agent access-token endpoint, sweep, manual.

Plan: docs/plans/oauth2_app_credentials_plan.md §1.7, §4.1 (D-4). The provider
is the recording fake of ``tests/utils/oauth_app.py``. Like
``test_oauth_refresh_on_sync.py`` this module overrides the credentials
``patch_external_services`` fixture, so the REAL refresh runs on env sync.

Refresh answers come from :class:`RotatingRefresh`: every refresh issues a new
access/refresh pair (``odoo-access-r1`` / ``odoo-refresh-r1``, ...), so each
request proves which refresh token the previous one stored.
"""
import json
import time
import uuid
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core import security
from app.core.config import settings
from app.models import Credential
from tests.stubs.environment_adapter_stub import EnvironmentTestAdapter
from tests.stubs.socketio_stub import StubSocketIOConnector
from tests.utils.agent import create_agent_via_api, get_agent
from tests.utils.agent_env import create_env_with_token
from tests.utils.background_tasks import drain_tasks
from tests.utils.credential import link_credential_to_agent, real_credentials_json
from tests.utils.oauth_app import (
    CLIENT_ID,
    CLIENT_SECRET,
    GRANT_REFRESH,
    TOKEN_URL,
    authorize_and_callback,
    create_oauth2_app_credential,
    create_oauth_app,
    fake_provider,
    get_oauth_metadata,
    google_unconfigured,
    odoo_token_response,
    update_oauth_app,
)
from tests.utils.oauth_refresh import run_oauth_refresh_sweep

API = settings.API_V1_STR


@pytest.fixture(autouse=True)
def patch_external_services():
    """Override the conftest fixture: keep the REAL credential refresh, Google OFF."""
    with (
        patch("app.services.events.event_service.socketio_connector", StubSocketIOConnector()),
        google_unconfigured(),
    ):
        yield


class RotatingRefresh:
    """Refresh answer issuing ``odoo-access-r<n>`` / ``odoo-refresh-r<n>``."""

    def __init__(self, expires_in: int = 3600) -> None:
        self.expires_in = expires_in
        self.issued = 0

    def __call__(self, _request: httpx.Request) -> httpx.Response:
        self.issued += 1
        return httpx.Response(200, json=odoo_token_response(
            access_token=f"odoo-access-r{self.issued}",
            refresh_token=f"odoo-refresh-r{self.issued}",
            expires_in=self.expires_in,
        ))


class Ctx:
    def __init__(self, agent, adapter, env_headers, headers, su_headers):
        self.agent = agent
        self.adapter = adapter
        self.env_headers = env_headers
        self.headers = headers
        self.su = su_headers

    def pushed(self, credential_id: str) -> dict | None:
        for e in real_credentials_json(self.adapter.credentials_set):
            if e["id"] == credential_id:
                return e
        return None


@pytest.fixture
def ctx(client: TestClient, superuser_token_headers, patch_environment_adapter, db: Session) -> Ctx:
    agent = create_agent_via_api(client, superuser_token_headers)
    drain_tasks()
    agent = get_agent(client, superuser_token_headers, agent["id"])
    adapter = EnvironmentTestAdapter()
    patch_environment_adapter.get_adapter = lambda env: adapter
    me = client.get(f"{API}/users/me", headers=superuser_token_headers).json()
    _env, env_headers = create_env_with_token(db, agent["id"], me["id"])
    return Ctx(agent, adapter, env_headers, superuser_token_headers, superuser_token_headers)


def _granted(client, c: Ctx, fake, *, expires_in: int, **app_over) -> tuple[dict, dict]:
    app = create_oauth_app(client, c.su, **app_over)
    cred = create_oauth2_app_credential(client, c.headers, app["id"])
    fake.code_answer = (200, odoo_token_response(expires_in=expires_in))
    authorize_and_callback(client, c.headers, cred["id"], provider=fake)
    return app, cred


def _access_token(client, c: Ctx, credential_id: str, min_ttl: int = 300):
    return client.post(
        f"{API}/agent/credentials/{credential_id}/access-token",
        headers=c.env_headers,
        json={"min_ttl": min_ttl},
    )


def test_near_expiry_refresh_uses_stored_endpoint_and_saves_rotated_refresh_token(
    client: TestClient, ctx: Ctx
) -> None:
    """
    1. A 60 s grant is linked → the sync refreshes it first: POST to the stored
       token_endpoint verbatim (its query kept), grant_type=refresh_token, the
       granted refresh token, client auth (basic); the pushed token is new
    2. The access-token endpoint refreshes again (still near expiry) with the
       ROTATED refresh token → 200, refreshed true
    """
    with fake_provider() as fake:
        rotating = RotatingRefresh(expires_in=60)
        fake.refresh_answer = rotating
        _app, cred = _granted(
            client, ctx, fake, expires_in=60, token_endpoint=f"{TOKEN_URL}?db=odoo_test"
        )
        link_credential_to_agent(client, ctx.headers, ctx.agent["id"], cred["id"])

        (first,) = fake.token_calls("refresh_token")
        assert first.url == TOKEN_URL and first.query == {"db": ["odoo_test"]}
        assert first.form == {"grant_type": "refresh_token", "refresh_token": GRANT_REFRESH}
        assert first.headers["authorization"].startswith("Basic ")
        pushed = ctx.pushed(cred["id"])
        assert pushed["credential_data"]["access_token"] == "odoo-access-r1"

        r = _access_token(client, ctx, cred["id"])
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["access_token"] == "odoo-access-r2"
        assert body["refreshed"] is True
        assert body["token_type"] == "Bearer"
        assert body["expires_at"] > time.time()
        assert "refresh_token" not in r.text and "odoo-refresh" not in r.text

        second = fake.token_calls("refresh_token")[1]
        assert second.form["refresh_token"] == "odoo-refresh-r1"

    meta = get_oauth_metadata(client, ctx.headers, cred["id"])
    assert meta["status"] == "ready" and meta["refresh_error"] is None


def test_client_secret_post_refresh_sends_credentials_in_the_body(
    client: TestClient, ctx: Ctx
) -> None:
    with fake_provider() as fake:
        fake.refresh_answer = RotatingRefresh()
        _app, cred = _granted(
            client, ctx, fake, expires_in=60, token_endpoint_auth_method="client_secret_post"
        )
        link_credential_to_agent(client, ctx.headers, ctx.agent["id"], cred["id"])
    (call,) = fake.token_calls("refresh_token")
    assert "authorization" not in call.headers
    assert call.form == {
        "grant_type": "refresh_token",
        "refresh_token": GRANT_REFRESH,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
    }


def test_invalid_grant_needs_reauth_stops_automatic_calls_and_manual_refresh_bypasses(
    client: TestClient, ctx: Ctx
) -> None:
    """
    1. Sync refresh answered 400 invalid_grant → metadata reauth_required
    2. Access-token endpoint → 409 reauthorization_required, no provider call;
       the sweep makes none either
    3. Manual POST /oauth/refresh calls the provider anyway → ready again
    """
    with fake_provider() as fake:
        fake.refresh_answer = (400, {"error": "invalid_grant"})
        _app, cred = _granted(client, ctx, fake, expires_in=60)
        link_credential_to_agent(client, ctx.headers, ctx.agent["id"], cred["id"])
        assert len(fake.token_calls("refresh_token")) == 1

        meta = get_oauth_metadata(client, ctx.headers, cred["id"])
        assert meta["status"] == "reauth_required"
        assert meta["needs_reauthorization"] is True
        assert "invalid_grant" in meta["refresh_error"]

        r = _access_token(client, ctx, cred["id"])
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["code"] == "reauthorization_required"
        assert len(fake.token_calls("refresh_token")) == 1

        fake.refresh_answer = RotatingRefresh()
        manual = client.post(
            f"{API}/credentials/{cred['id']}/oauth/refresh", headers=ctx.headers
        )
        assert manual.status_code == 200, manual.text
        assert manual.json()["expires_at"] > time.time() + 3000
        assert len(fake.token_calls("refresh_token")) == 2

    meta = get_oauth_metadata(client, ctx.headers, cred["id"])
    assert meta["status"] == "ready"
    assert meta["needs_reauthorization"] is False and meta["refresh_error"] is None


@pytest.mark.parametrize(
    "failure",
    [(503, {"error": "temporarily_unavailable"}), httpx.ConnectError("refused")],
    ids=["http-503", "network-error"],
)
def test_provider_error_is_502_and_cooldown_makes_no_second_call(
    client: TestClient, ctx: Ctx, failure
) -> None:
    """
    1. An expired grant is linked; the sync refresh fails → provider_error recorded
    2. Access-token within the cooldown → 502 provider_error + Retry-After, no call
    3. Status stays ready (not a re-authorization)
    """
    with fake_provider() as fake:
        fake.refresh_answer = failure
        _app, cred = _granted(client, ctx, fake, expires_in=-30)
        link_credential_to_agent(client, ctx.headers, ctx.agent["id"], cred["id"])
        assert len(fake.token_calls("refresh_token")) == 1

        r = _access_token(client, ctx, cred["id"])
        assert r.status_code == 502, r.text
        assert r.json()["detail"]["code"] == "provider_error"
        assert int(r.headers["retry-after"]) >= 1
        assert len(fake.token_calls("refresh_token")) == 1

    meta = get_oauth_metadata(client, ctx.headers, cred["id"])
    assert meta["status"] == "ready"
    assert meta["needs_reauthorization"] is False
    assert meta["refresh_error"]


def test_disabled_app_refuses_tokens_without_network_and_writes_nothing(
    client: TestClient, ctx: Ctx, db: Session
) -> None:
    """
    1. A near-expiry grant is linked (one sync refresh)
    2. Admin disables the app → the resync, the access-token endpoint (409
       oauth_app_disabled) and the sweep make no provider call
    3. Re-enabling: no refresh error was recorded, expiry unchanged
    """
    with fake_provider() as fake:
        fake.refresh_answer = RotatingRefresh(expires_in=60)
        app, cred = _granted(client, ctx, fake, expires_in=60)
        link_credential_to_agent(client, ctx.headers, ctx.agent["id"], cred["id"])
        before = get_oauth_metadata(client, ctx.headers, cred["id"])
        calls = len(fake.requests)

        update_oauth_app(client, ctx.su, app["id"], enabled=False)
        r = _access_token(client, ctx, cred["id"])
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["code"] == "oauth_app_disabled"
        stats = run_oauth_refresh_sweep(db)
        assert stats["refreshed"] == 0
        assert len(fake.requests) == calls

        update_oauth_app(client, ctx.su, app["id"], enabled=True)
    after = get_oauth_metadata(client, ctx.headers, cred["id"])
    assert after["status"] == "ready"
    assert after["refresh_error"] is None
    assert after["expires_at"] == before["expires_at"]


def test_sweep_refreshes_oauth2_app_credential_of_a_running_env(
    client: TestClient, ctx: Ctx, db: Session
) -> None:
    with fake_provider() as fake:
        rotating = RotatingRefresh(expires_in=60)
        fake.refresh_answer = rotating
        _app, cred = _granted(client, ctx, fake, expires_in=60)
        link_credential_to_agent(client, ctx.headers, ctx.agent["id"], cred["id"])
        assert ctx.pushed(cred["id"])["credential_data"]["access_token"] == "odoo-access-r1"

        # The sweep's refresh lasts an hour, so its own push needs no refresh.
        rotating.expires_in = 3600
        stats = run_oauth_refresh_sweep(db)
        assert stats["refreshed"] >= 1, stats
        assert ctx.pushed(cred["id"])["credential_data"]["access_token"] == "odoo-access-r2"
        refreshes = fake.token_calls("refresh_token")
        assert len(refreshes) == 2
        assert refreshes[-1].form["refresh_token"] == "odoo-refresh-r1"


def test_access_token_for_never_authorized_credential_is_409(
    client: TestClient, ctx: Ctx
) -> None:
    app = create_oauth_app(client, ctx.su)
    cred = create_oauth2_app_credential(client, ctx.headers, app["id"])
    with fake_provider() as fake:
        link_credential_to_agent(client, ctx.headers, ctx.agent["id"], cred["id"])
        r = _access_token(client, ctx, cred["id"])
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "reauthorization_required"
    assert fake.requests == []


# ── invalid_client, scope, concurrent-save merge ─────────────────────────────


@pytest.mark.parametrize("status", [400, 401])
def test_invalid_client_is_a_provider_error_with_an_admin_message(
    client: TestClient, ctx: Ctx, status: int
) -> None:
    """A rejected client secret is the app's fault, not the grant's: cooldown
    (provider_error, 502), status stays ready, the message names the app."""
    with fake_provider() as fake:
        fake.refresh_answer = (status, {"error": "invalid_client"})
        app, cred = _granted(client, ctx, fake, expires_in=-30)
        link_credential_to_agent(client, ctx.headers, ctx.agent["id"], cred["id"])

        r = _access_token(client, ctx, cred["id"])
        assert r.status_code == 502, r.text
        assert r.json()["detail"]["code"] == "provider_error"
        assert len(fake.token_calls("refresh_token")) == 1

    meta = get_oauth_metadata(client, ctx.headers, cred["id"])
    assert meta["status"] == "ready" and meta["needs_reauthorization"] is False
    assert meta["refresh_error"] == (
        f"{app['name']} rejected the OAuth application's client credentials "
        "(invalid_client). An administrator must check the OAuth application's "
        "client credentials."
    )


def test_refresh_stores_the_scope_from_the_response(
    client: TestClient, ctx: Ctx, db: Session
) -> None:
    with fake_provider() as fake:
        _app, cred = _granted(client, ctx, fake, expires_in=3600)
        assert _stored(db, cred["id"])["scope"] == "all"
        fake.refresh_answer = (
            200,
            odoo_token_response(access_token="odoo-access-s", scope="read write"),
        )
        r = client.post(f"{API}/credentials/{cred['id']}/oauth/refresh", headers=ctx.headers)
        assert r.status_code == 200, r.text

    assert _stored(db, cred["id"])["scope"] == "read write"


def _concurrent_save(db: Session, credential_id: str, **changes):
    """Rewrite the stored blob as another request would (during the provider call)."""
    row = db.get(Credential, uuid.UUID(credential_id))
    data = json.loads(security.decrypt_field(row.encrypted_data))
    data.update(changes)
    row.encrypted_data = security.encrypt_field(json.dumps(data))
    db.add(row)
    db.commit()


def _stored(db: Session, credential_id: str) -> dict:
    db.expire_all()
    row = db.get(Credential, uuid.UUID(credential_id))
    return json.loads(security.decrypt_field(row.encrypted_data))


def test_concurrent_save_with_same_refresh_token_keeps_the_rotated_token(
    client: TestClient, ctx: Ctx, db: Session
) -> None:
    """
    1. The provider rotates the refresh token; meanwhile another save changes a
       different field but keeps the refresh token this refresh used
    2. The response is applied onto the CURRENT data: rotated tokens stored,
       the concurrent change preserved; the next refresh uses the rotated token
    """
    with fake_provider() as fake:
        _app, cred = _granted(client, ctx, fake, expires_in=3600)
        rotating = RotatingRefresh()

        def answer(request: httpx.Request) -> httpx.Response:
            _concurrent_save(db, cred["id"], concurrent_marker="kept")
            return rotating(request)

        fake.refresh_answer = answer
        r = client.post(f"{API}/credentials/{cred['id']}/oauth/refresh", headers=ctx.headers)
        assert r.status_code == 200, r.text

        stored = _stored(db, cred["id"])
        assert stored["refresh_token"] == "odoo-refresh-r1"
        assert stored["access_token"] == "odoo-access-r1"
        assert stored["concurrent_marker"] == "kept"

        fake.refresh_answer = rotating
        client.post(f"{API}/credentials/{cred['id']}/oauth/refresh", headers=ctx.headers)
        assert fake.token_calls("refresh_token")[-1].form["refresh_token"] == "odoo-refresh-r1"


def test_concurrent_new_grant_discards_the_stale_refresh_response(
    client: TestClient, ctx: Ctx, db: Session
) -> None:
    """A re-authorization landed during the call (different refresh token): the
    stale response is dropped and the new grant's tokens survive."""
    with fake_provider() as fake:
        _app, cred = _granted(client, ctx, fake, expires_in=3600)
        rotating = RotatingRefresh()

        def answer(request: httpx.Request) -> httpx.Response:
            _concurrent_save(
                db, cred["id"],
                refresh_token="odoo-refresh-new-grant", access_token="odoo-access-new-grant",
            )
            return rotating(request)

        fake.refresh_answer = answer
        client.post(f"{API}/credentials/{cred['id']}/oauth/refresh", headers=ctx.headers)

        stored = _stored(db, cred["id"])
        assert stored["refresh_token"] == "odoo-refresh-new-grant"
        assert stored["access_token"] == "odoo-access-new-grant"
