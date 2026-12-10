"""``oauth2_app`` materialization into an agent env's ``credentials.json``.

Plan: docs/plans/oauth2_app_credentials_plan.md §1.8, §4.1 (D-3, D-4). The
grant runs against the recording fake provider; pushes are read from
``EnvironmentTestAdapter.credentials_set`` (pattern:
``test_credential_service_uri_env_sync.py``). The credentials conftest's
refresh no-op stays on: these tests are about what is pushed, not refresh.

App-level fields (``api_base_url``, ``agent_params``, ``oauth_app_name``) are
resolved at materialization, so they are asserted on the push that follows an
admin PATCH, never on the stored blob.
"""
import uuid

import pytest
from fastapi.testclient import TestClient

from tests.stubs.environment_adapter_stub import EnvironmentTestAdapter
from tests.utils.agent import create_agent_via_api, get_agent
from tests.utils.background_tasks import drain_tasks
from tests.utils.credential import (
    get_credential,
    link_credential_to_agent,
    real_credentials_json,
)
from tests.utils.oauth_app import (
    CLIENT_ID,
    CLIENT_SECRET,
    GRANT_ACCESS,
    GRANT_REFRESH,
    ODOO_BACKEND,
    authorize_and_callback,
    create_oauth2_app_credential,
    create_oauth_app,
    fake_provider,
    google_unconfigured,
    odoo_userinfo,
    update_oauth_app,
)

WHITELIST = {
    "access_token", "token_type", "expires_at", "scope", "granted_user_email",
    "granted_user_name", "api_base_url", "agent_params", "oauth_app_name", "identity",
}


@pytest.fixture(autouse=True)
def _google_off():
    with google_unconfigured():
        yield


class Env:
    def __init__(self, client, headers, patch_environment_adapter):
        agent = create_agent_via_api(client, headers)
        drain_tasks()
        self.agent = get_agent(client, headers, agent["id"])
        assert self.agent["active_environment_id"] is not None
        self.adapter = EnvironmentTestAdapter()
        patch_environment_adapter.get_adapter = lambda env: self.adapter

    def entry(self, credential_id: str) -> dict:
        entries = {e["id"]: e for e in real_credentials_json(self.adapter.credentials_set)}
        assert credential_id in entries, "credential was not pushed to the env"
        return entries[credential_id]


@pytest.fixture
def env(client: TestClient, superuser_token_headers, patch_environment_adapter) -> Env:
    return Env(client, superuser_token_headers, patch_environment_adapter)


def _linked_grant(client, su, env: Env, **app_over) -> tuple[dict, dict]:
    app = create_oauth_app(client, su, **app_over)
    cred = create_oauth2_app_credential(client, su, app["id"])
    with fake_provider() as fake:
        authorize_and_callback(client, su, cred["id"], provider=fake)
        link_credential_to_agent(client, su, env.agent["id"], cred["id"])
    return app, cred


def test_entry_carries_only_whitelisted_fields(
    client: TestClient, superuser_token_headers, env: Env
) -> None:
    app, cred = _linked_grant(client, superuser_token_headers, env)

    entry = env.entry(cred["id"])
    assert entry["type"] == "oauth2_app"
    assert "unavailable_reason" not in entry
    data = entry["credential_data"]
    assert set(data) <= WHITELIST, set(data) - WHITELIST
    assert data["access_token"] == GRANT_ACCESS
    assert data["token_type"] == "Bearer"
    assert data["scope"] == "all"
    assert data["granted_user_email"] == "jane.doe@example.com"
    assert data["granted_user_name"] == "Jane Doe"
    assert data["identity"] == odoo_userinfo()
    assert data["api_base_url"] == ODOO_BACKEND
    assert data["agent_params"] == {"database": "odoo_test"}
    assert data["oauth_app_name"] == app["name"]

    text = str(entry)
    for forbidden in (
        "refresh_token", "client_secret", "client_id", "granted_at", "refresh_error",
        "refresh_attempted_at", "oauth_app_id", GRANT_REFRESH, CLIENT_SECRET, CLIENT_ID,
    ):
        assert forbidden not in text, forbidden


def test_app_fields_follow_an_admin_patch_made_after_the_grant(
    client: TestClient, superuser_token_headers, env: Env
) -> None:
    """The PATCH resyncs the agent; the pushed entry carries the new values
    while the token and identity copied at grant time are unchanged."""
    su = superuser_token_headers
    app, cred = _linked_grant(client, su, env)

    new_name = f"{app['name']} Prod"
    update_oauth_app(
        client, su, app["id"],
        name=new_name,
        api_base_url="https://erp.example.com",
        agent_params={"database": "prod", "company_id": 1},
    )

    data = env.entry(cred["id"])["credential_data"]
    assert data["oauth_app_name"] == new_name
    assert data["api_base_url"] == "https://erp.example.com"
    assert data["agent_params"] == {"database": "prod", "company_id": 1}
    assert data["access_token"] == GRANT_ACCESS
    assert data["identity"] == odoo_userinfo()


def test_disabled_app_entry_has_no_token_and_an_unavailable_reason(
    client: TestClient, superuser_token_headers, env: Env
) -> None:
    """
    1. Admin disables the app → the resynced entry has no access_token and
       top-level unavailable_reason oauth_app_disabled; app fields still present
    2. Re-enabling restores the token at once (nothing was erased)
    """
    su = superuser_token_headers
    app, cred = _linked_grant(client, su, env)

    update_oauth_app(client, su, app["id"], enabled=False)
    entry = env.entry(cred["id"])
    assert entry["unavailable_reason"] == "oauth_app_disabled"
    assert "access_token" not in entry["credential_data"]
    assert GRANT_ACCESS not in str(entry)
    assert entry["credential_data"]["oauth_app_name"] == app["name"]

    update_oauth_app(client, su, app["id"], enabled=True)
    entry = env.entry(cred["id"])
    assert "unavailable_reason" not in entry
    assert entry["credential_data"]["access_token"] == GRANT_ACCESS


def test_changed_default_service_uri_moves_matching_credentials_and_resyncs(
    client: TestClient, superuser_token_headers, env: Env
) -> None:
    """
    Plan: docs/plans/oauth_app_default_service_uri_plan.md §3 (D7, S5).
      1. App A (derived default), a granted credential on A's default, a
         credential of A with a customised slot, and a credential of app B
         that names A's default explicitly; all linked to the agent
      2. Admin PATCHes A's default → the credential on the old default moves
         to the new one; the customised one and B's credential do not
      3. The agent is re-synced: the pushed entries carry the new slot for
         the moved credential and the old values for the others
      4. A PATCH that leaves the default unchanged moves nothing

    The addons directory cache invalidation on this PATCH is covered in
    ``tests/api/addons/addons_directory_test.py`` (the ETag is a hash of the
    page, so only a slot that resolves differently can show it).
    """
    su = superuser_token_headers
    tag = uuid.uuid4().hex[:8]
    app, moved = _linked_grant(client, su, env, api_base_url=f"https://do-{tag}.example.com")
    old = app["default_service_uri"]
    assert old == f"com.example.do-{tag}"
    assert moved["service_uri"] == old

    custom_slot = f"https://custom-{tag}.example.com"
    custom = create_oauth2_app_credential(client, su, app["id"], service_uri=custom_slot)
    other_app = create_oauth_app(client, su, default_service_uri=f"com.example.other-{tag}")
    foreign = create_oauth2_app_credential(client, su, other_app["id"], service_uri=old)
    for cred in (custom, foreign):
        link_credential_to_agent(client, su, env.agent["id"], cred["id"])
    assert env.entry(moved["id"])["service_uri"] == old

    env.adapter.credentials_set = {}

    # ── Phase 2: PATCH the default ────────────────────────────────────
    new = f"com.example.moved-{tag}"
    assert update_oauth_app(client, su, app["id"], default_service_uri=new)[
        "default_service_uri"
    ] == new
    assert get_credential(client, su, moved["id"])["service_uri"] == new
    assert get_credential(client, su, custom["id"])["service_uri"] == custom_slot
    assert get_credential(client, su, foreign["id"])["service_uri"] == old

    # ── Phase 3: the agent was re-synced with the new slot ────────────
    assert env.entry(moved["id"])["service_uri"] == new
    assert env.entry(custom["id"])["service_uri"] == custom_slot
    assert env.entry(foreign["id"])["service_uri"] == old

    # ── Phase 4: an unchanged default moves nothing ───────────────────
    update_oauth_app(client, su, app["id"], default_service_uri=new.upper())
    assert get_credential(client, su, foreign["id"])["service_uri"] == old
    assert get_credential(client, su, moved["id"])["service_uri"] == new
