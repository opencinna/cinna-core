"""``api_token`` credential fields: auth schemes and extra parameters (V1).

Covers create/update validation (422 ``{"detail": msg}`` for every message),
the with-data round trip, the server-owned ``declared_fields`` rule, the
completeness ``status`` and the install ``setup-credentials`` route.

Pure derivation/validation rules: ``tests/unit/test_api_token_auth.py``.
Env sync output: ``test_api_token_fields_env_sync.py``.
"""
import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from tests.utils.bundle import install_bundle, make_bundle_public, publish_bundle
from tests.utils.credential import (
    create_random_credential,
    get_credential,
    get_credential_with_data,
    link_credential_to_agent,
    update_credential,
)
from tests.utils.skill_catalog import make_agent_with_env, make_developer
from tests.utils.user import create_random_user, user_authentication_headers
from tests.utils.utils import random_lower_string

API = settings.API_V1_STR
CREDS = f"{API}/credentials"


def _post(client, headers, data, *, name=None):
    return client.post(
        f"{CREDS}/",
        headers=headers,
        json={
            "name": name or f"tok-{random_lower_string()[:10]}",
            "type": "api_token",
            "credential_data": data,
        },
    )


def _put(client, headers, cid, data):
    return client.put(f"{CREDS}/{cid}", headers=headers, json={"credential_data": data})


def test_create_and_update_each_scheme_with_params_round_trips(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. Create a basic credential with a templated username and params
    2. with-data returns the stored inputs, secret param in clear, to the owner
    3. Update to query, then custom, then bearer; inputs of other schemes survive
    4. Another user can neither read the data nor update it
    """
    h = superuser_token_headers

    # ── Phase 1: basic with params ────────────────────────────────────────
    r = _post(
        client, h,
        {
            "api_token": "tok-basic-1",
            "api_token_type": "basic",
            "basic_username": "{param.email}",
            "params": [
                {"key": "email", "value": "me@org.com", "secret": False},
                {"key": "acct", "value": "acct-secret-9", "secret": True},
            ],
        },
    )
    assert r.status_code == 200, r.text
    cid = r.json()["id"]
    assert r.json()["status"] == "complete"

    # ── Phase 2: with-data (owner) ────────────────────────────────────────
    data = get_credential_with_data(client, h, cid)["credential_data"]
    assert data["api_token_type"] == "basic"
    assert data["basic_username"] == "{param.email}"
    assert data["params"] == [
        {"key": "email", "value": "me@org.com", "secret": False},
        {"key": "acct", "value": "acct-secret-9", "secret": True},
    ]

    # ── Phase 3: scheme switches keep the other schemes' inputs ───────────
    r = _put(client, h, cid, {**data, "api_token_type": "query", "query_param_name": "api_key"})
    assert r.status_code == 200, r.text
    data = get_credential_with_data(client, h, cid)["credential_data"]
    assert data["api_token_type"] == "query"
    assert data["query_param_name"] == "api_key"
    assert data["basic_username"] == "{param.email}"

    r = _put(
        client, h, cid,
        {**data, "api_token_type": "custom", "api_token_template": "X-Acct: {param.acct}:{TOKEN}"},
    )
    assert r.status_code == 200, r.text
    r = _put(client, h, cid, {"api_token": "tok-b", "api_token_type": "bearer"})
    assert r.status_code == 200, r.text
    assert get_credential_with_data(client, h, cid)["credential_data"]["api_token_type"] == "bearer"

    # ── Phase 4: another user is rejected ─────────────────────────────────
    other = create_random_user(client)
    oh = user_authentication_headers(
        client=client, email=other["email"], password=other["_password"]
    )
    assert client.get(f"{CREDS}/{cid}/with-data", headers=oh).status_code in (400, 403, 404)
    assert _put(client, oh, cid, {"api_token": "x"}).status_code in (400, 403, 404)


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"api_token_type": "oauth"}, "invalid api_token_type 'oauth'"),
        ({"params": "nope"}, "params must be a list of {key, value, secret}"),
        (
            {"params": [{"key": f"k{i}", "value": "", "secret": False} for i in range(21)]},
            "too many params (max 20)",
        ),
        ({"params": [{"key": "Bad Key", "value": "v"}]}, "invalid param key 'Bad Key'"),
        (
            {"params": [{"key": "a", "value": "1"}, {"key": "a", "value": "2"}]},
            "duplicate param key 'a'",
        ),
        (
            {"params": [{"key": "a", "value": "x" * 4097, "secret": True}]},
            "param 'a' value is too long (max 4096)",
        ),
        (
            {"api_token_type": "basic", "api_token": "t"},
            "basic_username is required for api_token_type 'basic'",
        ),
        (
            {"api_token_type": "query", "api_token": "t"},
            "query_param_name is required for api_token_type 'query'",
        ),
        (
            {"api_token_type": "query", "api_token": "t", "query_param_name": "bad name"},
            "invalid query_param_name 'bad name'",
        ),
        (
            {"api_token_type": "custom", "api_token_template": "X: {param.zz}"},
            "api_token_template references unknown param 'zz'",
        ),
        (
            {"api_token_type": "basic", "basic_username": "{param.zz}"},
            "basic_username references unknown param 'zz'",
        ),
    ],
    ids=[
        "type", "params-shape", "too-many", "bad-key", "duplicate", "too-long",
        "basic-username", "query-name", "query-name-invalid",
        "template-unknown", "username-unknown",
    ],
)
def test_invalid_api_token_data_is_422_with_the_message_on_create_and_update(
    client: TestClient, superuser_token_headers: dict[str, str], data: dict, message: str
) -> None:
    """Each validation message comes back verbatim as ``{"detail": msg}``, never a value."""
    h = superuser_token_headers
    r = _post(client, h, data)
    assert r.status_code == 422, r.text
    assert r.json() == {"detail": message}
    assert "x" * 50 not in r.text

    good = create_random_credential(client, h, credential_type="api_token")
    r = _put(client, h, good["id"], data)
    assert r.status_code == 422, r.text
    assert r.json() == {"detail": message}
    # the stored credential is untouched
    kept = get_credential_with_data(client, h, good["id"])["credential_data"]
    assert kept["api_token"] == "sk-test-token-789"


def test_declared_fields_is_server_owned_and_status_tracks_required_params(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. A posted ``declared_fields`` is dropped on create
    2. Status follows completeness: basic without token is incomplete
    3. Draft ``{}`` is accepted (incomplete)
    4. A posted ``declared_fields`` is dropped on update too
    """
    h = superuser_token_headers

    # ── Phase 1: posted declared_fields dropped on create ─────────────────
    r = _post(
        client, h,
        {
            "api_token": "t",
            "declared_fields": [{"key": "email", "label": "E", "required": True, "secret": False}],
        },
    )
    assert r.status_code == 200, r.text
    cid = r.json()["id"]
    assert "declared_fields" not in get_credential_with_data(client, h, cid)["credential_data"]
    assert r.json()["status"] == "complete"

    # ── Phase 2: scheme input / token drive status ────────────────────────
    r = _post(client, h, {"api_token_type": "basic", "basic_username": "u"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "incomplete"
    r = _post(client, h, {"api_token_type": "query", "query_param_name": "k", "api_token": "t"})
    assert r.json()["status"] == "complete"

    # ── Phase 3: drafts ───────────────────────────────────────────────────
    r = _post(client, h, {})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "incomplete"

    # ── Phase 4: dropped on update ────────────────────────────────────────
    r = _put(
        client, h, cid,
        {"api_token": "t2", "declared_fields": [{"key": "x", "required": True}]},
    )
    assert r.status_code == 200, r.text
    assert "declared_fields" not in get_credential_with_data(client, h, cid)["credential_data"]
    assert get_credential(client, h, cid)["status"] == "complete"


def _installed_prefilled_placeholder(client, su):
    """Publisher bundles a non-shareable api_token; consumer installs it."""
    pub, pub_h = make_developer(client, su)
    agent_id, _ = make_agent_with_env(client, pub_h, "Fields-Publisher")
    cred = create_random_credential(client, pub_h, credential_type="api_token")
    update_credential(client, pub_h, cred["id"], allow_sharing=False)
    link_credential_to_agent(client, pub_h, agent_id, cred["id"])
    fresh = publish_bundle(client, pub_h, agent_id)
    make_bundle_public(client, pub_h, fresh["bundle_uuid"])
    consumer, consumer_h = make_developer(client, su)
    install = install_bundle(client, consumer_h, fresh["bundle_id"])
    return install["id"], consumer_h


def test_put_setup_credential_validates_api_token_data(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    PUT /agents/{id}/setup-credentials/{cid} maps ``ApiTokenDataError`` to 422
    like the credential routes, and accepts valid data.
    """
    install_id, ch = _installed_prefilled_placeholder(client, superuser_token_headers)
    r = client.get(f"{API}/agents/{install_id}/setup-credentials", headers=ch)
    assert r.status_code == 200, r.text
    cid = r.json()[0]["credential_id"] if "credential_id" in r.json()[0] else r.json()[0]["id"]

    url = f"{API}/agents/{install_id}/setup-credentials/{cid}"
    r = client.put(
        url, headers=ch,
        json={"credential_data": {"api_token": "t", "api_token_type": "basic"}},
    )
    assert r.status_code == 422, r.text
    assert r.json() == {"detail": "basic_username is required for api_token_type 'basic'"}

    r = client.put(
        url, headers=ch,
        json={"credential_data": {"api_token": "t", "params": [{"key": "A", "value": ""}]}},
    )
    assert r.status_code == 422, r.text
    assert r.json() == {"detail": "invalid param key 'A'"}

    r = client.put(
        url, headers=ch,
        json={
            "credential_data": {
                "api_token": "real-token",
                "api_token_type": "basic",
                "basic_username": "{param.email}",
                "params": [{"key": "email", "value": "me@org.com", "secret": False}],
            }
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "complete"
