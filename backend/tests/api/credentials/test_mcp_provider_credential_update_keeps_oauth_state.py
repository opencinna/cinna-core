"""Generic ``PUT /credentials/{id}`` on an ``oauth_dcr`` mcp_provider keeps its OAuth state.

Regression: a save from the edit form (partial ``credential_data`` holding only
``endpoint_url`` / ``auth_mode``) wiped the DCR client, tokens and refresh state.
Stored values win while the OAuth state is valid; switching auth mode or
changing the endpoint abandons it. Verified through ``GET /credentials/{id}/with-data``.
"""

from fastapi.testclient import TestClient

from tests.utils.credential import (
    create_random_credential,
    get_credential_with_data,
    update_credential,
)

ENDPOINT = "https://mcp.example.com/mcp"
EXPIRES_AT = 1_900_000_000
OAUTH_FIELDS = {
    "token": "tok",
    "oauth_client_id": "cid",
    "oauth_client_secret": "csec",
    "oauth_refresh_token": "rt",
    "oauth_token_endpoint": "https://as.example.com/token",
    "oauth_token_expires_at": EXPIRES_AT,
    "oauth_scope": "mcp",
}
STORED = {"endpoint_url": ENDPOINT, "auth_mode": "oauth_dcr", **OAUTH_FIELDS}


def _make(client: TestClient, headers: dict[str, str]) -> dict:
    return create_random_credential(
        client, headers, credential_type="mcp_provider", credential_data=dict(STORED)
    )


def _data(client: TestClient, headers: dict[str, str], cred_id: str) -> dict:
    return get_credential_with_data(client, headers, cred_id)["credential_data"]


def test_rename_with_minimal_payload_keeps_every_stored_key(
    client: TestClient, normal_user_token_headers: dict[str, str]
) -> None:
    cred = _make(client, normal_user_token_headers)
    assert _data(client, normal_user_token_headers, cred["id"]) == STORED

    updated = update_credential(
        client,
        normal_user_token_headers,
        cred["id"],
        name="renamed",
        credential_data={"endpoint_url": ENDPOINT, "auth_mode": "oauth_dcr"},
    )
    assert updated["name"] == "renamed"
    assert _data(client, normal_user_token_headers, cred["id"]) == STORED


def test_payload_with_only_endpoint_url_keeps_auth_mode_and_oauth_state(
    client: TestClient, normal_user_token_headers: dict[str, str]
) -> None:
    cred = _make(client, normal_user_token_headers)
    update_credential(
        client,
        normal_user_token_headers,
        cred["id"],
        name="renamed",
        credential_data={"endpoint_url": ENDPOINT},
    )
    assert _data(client, normal_user_token_headers, cred["id"]) == STORED


def test_payload_without_name_only_credential_data_empty_keeps_state(
    client: TestClient, normal_user_token_headers: dict[str, str]
) -> None:
    cred = _make(client, normal_user_token_headers)
    update_credential(client, normal_user_token_headers, cred["id"], credential_data={})
    assert _data(client, normal_user_token_headers, cred["id"]) == STORED


def test_stale_posted_oauth_values_are_ignored(
    client: TestClient, normal_user_token_headers: dict[str, str]
) -> None:
    cred = _make(client, normal_user_token_headers)
    update_credential(
        client,
        normal_user_token_headers,
        cred["id"],
        credential_data={
            "endpoint_url": ENDPOINT,
            "auth_mode": "oauth_dcr",
            "token": "stale-token",
            "oauth_refresh_token": "stale-rt",
            "oauth_token_expires_at": 1,
        },
    )
    assert _data(client, normal_user_token_headers, cred["id"]) == STORED


def test_trailing_slash_endpoint_is_same_endpoint(
    client: TestClient, normal_user_token_headers: dict[str, str]
) -> None:
    cred = _make(client, normal_user_token_headers)
    update_credential(
        client,
        normal_user_token_headers,
        cred["id"],
        credential_data={"endpoint_url": ENDPOINT + "/", "auth_mode": "oauth_dcr"},
    )
    data = _data(client, normal_user_token_headers, cred["id"])
    for key, value in OAUTH_FIELDS.items():
        assert data[key] == value


def test_switch_to_fixed_token_drops_oauth_state_and_keeps_posted_token(
    client: TestClient, normal_user_token_headers: dict[str, str]
) -> None:
    cred = _make(client, normal_user_token_headers)
    update_credential(
        client,
        normal_user_token_headers,
        cred["id"],
        credential_data={
            "endpoint_url": ENDPOINT,
            "auth_mode": "fixed_token",
            "token": "static-token",
            "oauth_client_id": "stale-cid",
            "oauth_refresh_token": "stale-rt",
        },
    )
    data = _data(client, normal_user_token_headers, cred["id"])
    assert data == {
        "endpoint_url": ENDPOINT,
        "auth_mode": "fixed_token",
        "token": "static-token",
    }


def test_endpoint_change_drops_oauth_state_and_posted_token(
    client: TestClient, normal_user_token_headers: dict[str, str]
) -> None:
    cred = _make(client, normal_user_token_headers)
    new_endpoint = "https://other.example.com/mcp"
    update_credential(
        client,
        normal_user_token_headers,
        cred["id"],
        credential_data={
            "endpoint_url": new_endpoint,
            "auth_mode": "oauth_dcr",
            "token": "stale-token",
            "oauth_client_id": "stale-cid",
            "last_error": "boom",
        },
    )
    data = _data(client, normal_user_token_headers, cred["id"])
    assert data == {
        "endpoint_url": new_endpoint,
        "auth_mode": "oauth_dcr",
    }  # auth_mode filled from stored


def test_null_auth_mode_and_endpoint_url_count_as_omitted(
    client: TestClient, normal_user_token_headers: dict[str, str]
) -> None:
    cred = _make(client, normal_user_token_headers)
    update_credential(
        client,
        normal_user_token_headers,
        cred["id"],
        credential_data={"endpoint_url": None, "auth_mode": None},
    )
    assert _data(client, normal_user_token_headers, cred["id"]) == STORED
