"""Unit tests: ``CredentialsService.apply_server_owned_fields`` (pure function).

The API-observable path is covered in
``tests/api/credentials/test_mcp_provider_credential_update_keeps_oauth_state.py``
and, for Google OAuth types, ``test_oauth_credential_update_keeps_grant_metadata.py``.
"""

from app.services.credentials.credentials_service import CredentialsService

EP = "https://mcp.example.com/mcp"
STORED = {
    "endpoint_url": EP,
    "auth_mode": "oauth_dcr",
    "token": "tok",
    "oauth_client_id": "cid",
    "oauth_refresh_token": "rt",
    "last_error": "old",
}


def _apply(payload: dict, stored: dict | None = None) -> dict:
    return CredentialsService.apply_server_owned_fields(
        credential_type="mcp_provider", stored=stored or STORED, payload=payload
    )


def test_minimal_payload_restores_everything() -> None:
    assert _apply({"endpoint_url": EP, "auth_mode": "oauth_dcr"}) == STORED


def test_omitted_auth_mode_and_endpoint_keep_stored_values() -> None:
    assert _apply({}) == STORED


def test_stale_posted_values_lose_to_stored() -> None:
    out = _apply({"auth_mode": "oauth_dcr", "token": "stale", "oauth_client_id": "x"})
    assert out["token"] == "tok" and out["oauth_client_id"] == "cid"


def test_fixed_token_switch_carries_nothing_keeps_posted_token() -> None:
    out = _apply(
        {
            "endpoint_url": EP,
            "auth_mode": "fixed_token",
            "token": "s",
            "oauth_client_id": "x",
        }
    )
    assert out == {"endpoint_url": EP, "auth_mode": "fixed_token", "token": "s"}


def test_endpoint_change_drops_oauth_and_token() -> None:
    out = _apply(
        {"endpoint_url": "https://o.example.com/mcp", "token": "s", "last_error": "e"}
    )
    assert out == {
        "endpoint_url": "https://o.example.com/mcp",
        "auth_mode": "oauth_dcr",
    }


def test_null_auth_mode_counts_as_omitted() -> None:
    assert _apply({"endpoint_url": EP, "auth_mode": None, "token": "stale"}) == STORED


def test_null_endpoint_url_counts_as_omitted() -> None:
    assert _apply({"endpoint_url": None, "auth_mode": "oauth_dcr"}) == STORED


def test_non_oauth_stored_mode_passes_payload_through() -> None:
    stored = {"endpoint_url": EP, "auth_mode": "fixed_token", "token": "a"}
    payload = {"endpoint_url": EP, "auth_mode": "fixed_token", "token": "b"}
    assert _apply(payload, stored) == payload


def test_google_oauth_type_keeps_all_stored_keys() -> None:
    stored = {"access_token": "a", "granted_user_email": "e@x.com"}
    out = CredentialsService.apply_server_owned_fields(
        credential_type="gtasks_oauth", stored=stored, payload={"access_token": "stale"}
    )
    assert out == stored
