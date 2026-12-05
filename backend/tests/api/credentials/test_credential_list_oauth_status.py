"""``oauth_status`` on credential lists and detail (plan: oauth_refresh_guard_and_list_status_plan §2, §4).

Values: pending_authorization | ready | reauth_required | app_disabled for Google
OAuth types and ``oauth2_app`` (null for every other type, and never any token
data). Surfaces: GET /credentials/, GET /credentials/{id}, POST/PUT responses,
GET /agents/{id}/credentials and the account CLI credential list.
"""
import time
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from tests.stubs.environment_adapter_stub import EnvironmentTestAdapter
from tests.stubs.socketio_stub import StubSocketIOConnector
from tests.utils.agent import create_agent_via_api, get_agent
from tests.utils.background_tasks import drain_tasks
from tests.utils.cli import (
    account_cli_headers,
    account_list_credentials,
    bootstrap_account_token,
)
from tests.utils.credential import create_random_credential, link_credential_to_agent
from tests.utils.oauth_app import (
    authorize_and_callback,
    create_oauth2_app_credential,
    create_oauth_app,
    fake_provider,
    google_unconfigured,
    odoo_token_response,
    update_oauth_app,
)

API = settings.API_V1_STR
_SECRET_KEYS = {"access_token", "refresh_token", "client_secret"}


@pytest.fixture(autouse=True)
def patch_external_services():
    """Keep the REAL credential refresh (as the refresh tests do), Google OFF."""
    with (
        patch("app.services.events.event_service.socketio_connector", StubSocketIOConnector()),
        google_unconfigured(),
    ):
        yield


def _keys(value) -> set[str]:
    if isinstance(value, dict):
        out = set(value)
        for v in value.values():
            out |= _keys(v)
        return out
    if isinstance(value, list):
        out: set[str] = set()
        for v in value:
            out |= _keys(v)
        return out
    return set()


def _statuses(rows: list[dict]) -> dict[str, str | None]:
    return {r["id"]: r["oauth_status"] for r in rows}


def _list(client: TestClient, headers) -> list[dict]:
    r = client.get(f"{API}/credentials/", headers=headers)
    assert r.status_code == 200, r.text
    assert not (_keys(r.json()) & _SECRET_KEYS)
    return r.json()["data"]


def _grant(client, headers, app_id, fake, *, expires_in=3600) -> dict:
    cred = create_oauth2_app_credential(client, headers, app_id)
    fake.code_answer = (200, odoo_token_response(expires_in=expires_in))
    authorize_and_callback(client, headers, cred["id"], provider=fake)
    return cred


def test_list_and_detail_report_oauth_status_for_every_state(
    client: TestClient, superuser_token_headers, patch_environment_adapter
) -> None:
    """
    1. oauth2_app: created (pending), granted (ready), invalid_grant refresh
       (reauth_required), app disabled (app_disabled); odoo-style api rows null
    2. A Google gmail_oauth blob is ready; a non-OAuth type is null
    3. GET /credentials/{id}, POST and PUT responses carry the same value
    4. The agent credential list and the account CLI list agree
    """
    su = superuser_token_headers
    agent = create_agent_via_api(client, su)
    drain_tasks()
    agent = get_agent(client, su, agent["id"])
    adapter = EnvironmentTestAdapter()
    patch_environment_adapter.get_adapter = lambda env: adapter

    with fake_provider() as fake:
        app = create_oauth_app(client, su)
        other_app = create_oauth_app(client, su, name="Second app")

        pending = create_oauth2_app_credential(client, su, app["id"])
        assert pending["oauth_status"] == "pending_authorization"

        ready = _grant(client, su, app["id"], fake)
        disabled = _grant(client, su, other_app["id"], fake)

        reauth = _grant(client, su, app["id"], fake, expires_in=-30)
        fake.refresh_answer = (400, {"error": "invalid_grant"})
        link_credential_to_agent(client, su, agent["id"], reauth["id"])

        gmail = create_random_credential(
            client, su, credential_type="gmail_oauth",
            credential_data={
                "access_token": "ya29.secret",
                "refresh_token": "1//refresh-secret",
                "token_type": "Bearer",
                "expires_at": int(time.time()) + 3600,
                "scope": "https://www.googleapis.com/auth/gmail.modify",
            },
        )
        plain = create_random_credential(client, su, credential_type="email_imap")
        link_credential_to_agent(client, su, agent["id"], ready["id"])
        link_credential_to_agent(client, su, agent["id"], pending["id"])

        update_oauth_app(client, su, other_app["id"], enabled=False)

    expected = {
        pending["id"]: "pending_authorization",
        ready["id"]: "ready",
        reauth["id"]: "reauth_required",
        disabled["id"]: "app_disabled",
        gmail["id"]: "ready",
        plain["id"]: None,
    }
    listed = _statuses(_list(client, su))
    for cid, value in expected.items():
        assert listed[cid] == value, cid

    for cid, value in expected.items():
        r = client.get(f"{API}/credentials/{cid}", headers=su)
        assert r.status_code == 200, r.text
        assert r.json()["oauth_status"] == value
        assert not (_keys(r.json()) & _SECRET_KEYS)

    # PUT response carries the status as well.
    r = client.put(f"{API}/credentials/{ready['id']}", headers=su, json={"notes": "x"})
    assert r.status_code == 200, r.text
    assert r.json()["oauth_status"] == "ready"

    # Single-row builders: with-data (tokens stay in credential_data only) and
    # the sharing toggle both carry the status.
    r = client.get(f"{API}/credentials/{ready['id']}/with-data", headers=su)
    assert r.status_code == 200, r.text
    assert r.json()["oauth_status"] == "ready"
    r = client.patch(
        f"{API}/credentials/{reauth['id']}/sharing", headers=su,
        json={"allow_sharing": True},
    )
    assert r.status_code == 200, r.text
    assert r.json()["oauth_status"] == "reauth_required"
    assert not (_keys(r.json()) & _SECRET_KEYS)

    r = client.get(f"{API}/agents/{agent['id']}/credentials", headers=su)
    assert r.status_code == 200, r.text
    assert not (_keys(r.json()) & _SECRET_KEYS)
    rows = r.json()["data"] if isinstance(r.json(), dict) else r.json()
    agent_statuses = _statuses(rows)
    assert agent_statuses[ready["id"]] == "ready"
    assert agent_statuses[pending["id"]] == "pending_authorization"
    assert agent_statuses[reauth["id"]] == "reauth_required"

    jwt, _ = bootstrap_account_token(client, su)
    cli_rows = account_list_credentials(client, account_cli_headers(jwt))
    cli = _statuses(cli_rows)
    for cid, value in expected.items():
        assert cli[cid] == value, cid
    assert not (_keys(cli_rows) & _SECRET_KEYS)

