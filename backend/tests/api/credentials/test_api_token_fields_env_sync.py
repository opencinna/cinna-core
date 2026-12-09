"""``api_token`` auth schemes and params in the env sync (V2).

Pattern of ``test_credential_service_uri_env_sync.py``. Covers:
  a) ``credentials.json`` ``credential_data`` carries the seven derived keys
     (header pair, query pair, ``auth_scheme``, ``params``,
     ``secret_param_keys``) plus ``service_uri``; raw stored inputs and
     ``declared_fields`` are not delivered.
  b) The README masks ``http_query_value`` and secret params and shows
     non-secret params.
  c) An old-shape bearer credential keeps the same header pair.
"""
from fastapi.testclient import TestClient

from tests.stubs.environment_adapter_stub import EnvironmentTestAdapter
from tests.utils.agent import create_agent_via_api, get_agent
from tests.utils.background_tasks import drain_tasks
from tests.utils.credential import (
    create_random_credential,
    link_credential_to_agent,
    real_credentials_json,
    update_credential,
)


def test_env_sync_delivers_derived_api_token_keys_and_masks_secrets_in_readme(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    1. A basic, a query and an old-shape bearer credential, each with a slot
    2. Linking syncs them: each entry has the C2 keys
    3. The README never shows the query value or a secret param, but does show
       a non-secret param
    """
    h = superuser_token_headers

    basic = create_random_credential(
        client, h, credential_type="api_token",
        credential_data={
            "api_token": "basic-token-aaaa",
            "api_token_type": "basic",
            "basic_username": "{param.email}",
            "params": [
                {"key": "email", "value": "me@org.com", "secret": False},
                {"key": "acct", "value": "acct-secret-zzzz", "secret": True},
            ],
        },
    )
    basic = update_credential(client, h, basic["id"], service_uri="basic-slot")
    query = create_random_credential(
        client, h, credential_type="api_token",
        credential_data={
            "api_token": "query-token-bbbb",
            "api_token_type": "query",
            "query_param_name": "api_key",
        },
    )
    query = update_credential(client, h, query["id"], service_uri="query-slot")
    bearer = create_random_credential(client, h, credential_type="api_token")

    agent = create_agent_via_api(client, h)
    drain_tasks()
    agent = get_agent(client, h, agent["id"])
    adapter = EnvironmentTestAdapter()
    patch_environment_adapter.get_adapter = lambda env: adapter
    for cred in (basic, query, bearer):
        link_credential_to_agent(client, h, agent["id"], cred["id"])

    env_data = adapter.credentials_set
    by_id = {e["id"]: e for e in real_credentials_json(env_data)}
    assert len(by_id) == 3

    # ── Phase 1: derived keys ─────────────────────────────────────────────
    b = by_id[basic["id"]]["credential_data"]
    assert b == {
        "http_header_name": "Authorization",
        "http_header_value": "Basic bWVAb3JnLmNvbTpiYXNpYy10b2tlbi1hYWFh",
        "http_query_name": None,
        "http_query_value": None,
        "auth_scheme": "basic",
        "params": {"email": "me@org.com", "acct": "acct-secret-zzzz"},
        "secret_param_keys": ["acct"],
        "service_uri": "basic-slot",
    }
    q = by_id[query["id"]]["credential_data"]
    assert q["http_header_name"] is None and q["http_header_value"] is None
    assert q["http_query_name"] == "api_key"
    assert q["http_query_value"] == "query-token-bbbb"
    assert q["auth_scheme"] == "query"
    assert q["params"] == {} and q["secret_param_keys"] == []
    for entry in (b, q):
        assert "declared_fields" not in entry
        assert "api_token" not in entry

    # ── Phase 2: old-shape bearer unchanged ───────────────────────────────
    old = by_id[bearer["id"]]["credential_data"]
    assert old["http_header_name"] == "Authorization"
    assert old["http_header_value"] == "Bearer sk-test-token-789"
    assert old["auth_scheme"] == "bearer"
    assert old["http_query_name"] is None and old["http_query_value"] is None

    # ── Phase 3: README masking ───────────────────────────────────────────
    readme = env_data.get("credentials_readme", "")
    assert readme
    assert "query-token-bbbb" not in readme
    assert "acct-secret-zzzz" not in readme
    assert "me@org.com" in readme
    assert "***REDACTED***" in readme
