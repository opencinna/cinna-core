"""Generic ``PUT /credentials/{id}`` on a Google OAuth credential keeps the stored blob.

Regression: a save with an empty/partial ``credential_data`` (as the edit form
sends) dropped the grant metadata (granted_user_email, granted_user_name,
granted_at), so ``GET /oauth/metadata`` lost user_email and granted_at. For
OAuth types the stored keys now win, including on conflict.

Verification goes through ``GET /credentials/{id}/oauth/metadata`` only.
"""
import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from tests.utils.credential import create_random_credential, update_credential

_BASE = settings.API_V1_STR
GRANTED_EMAIL = "granted.user@example.com"
GRANTED_NAME = "Granted User"
GRANTED_AT = 1_700_000_000
STORED_EXPIRES_AT = 9_999_999_999
STORED_SCOPE = "https://www.googleapis.com/auth/tasks"

OAUTH_TYPES = ["gtasks_oauth", "gcalendar_oauth"]


def _granted_credential(client: TestClient, headers: dict[str, str], type_: str) -> dict:
    """Credential whose blob has all 8 fields the OAuth callback writes."""
    return create_random_credential(
        client,
        headers,
        credential_type=type_,
        credential_data={
            "access_token": "ya29.stored-access",
            "refresh_token": "1//stored-refresh",
            "token_type": "Bearer",
            "expires_at": STORED_EXPIRES_AT,
            "scope": STORED_SCOPE,
            "granted_user_email": GRANTED_EMAIL,
            "granted_user_name": GRANTED_NAME,
            "granted_at": GRANTED_AT,
        },
    )


def _metadata(client: TestClient, headers: dict[str, str], credential_id: str) -> dict:
    r = client.get(f"{_BASE}/credentials/{credential_id}/oauth/metadata", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("type_", OAUTH_TYPES)
def test_empty_credential_data_save_keeps_grant_metadata(
    client: TestClient, normal_user_token_headers: dict[str, str], type_: str
) -> None:
    cred = _granted_credential(client, normal_user_token_headers, type_)
    before = _metadata(client, normal_user_token_headers, cred["id"])
    assert before["user_email"] == GRANTED_EMAIL
    assert before["granted_at"] == GRANTED_AT

    updated = update_credential(
        client,
        normal_user_token_headers,
        cred["id"],
        name="renamed",
        service_uri="x",
        credential_data={},
    )
    assert updated["name"] == "renamed"

    after = _metadata(client, normal_user_token_headers, cred["id"])
    assert after["user_email"] == GRANTED_EMAIL
    assert after["user_name"] == GRANTED_NAME
    assert after["granted_at"] == GRANTED_AT
    assert after["expires_at"] == STORED_EXPIRES_AT
    assert after["scopes"] == before["scopes"]
    assert after["needs_reauthorization"] is False


@pytest.mark.parametrize("type_", OAUTH_TYPES)
def test_conflicting_credential_data_does_not_overwrite_stored_values(
    client: TestClient, normal_user_token_headers: dict[str, str], type_: str
) -> None:
    # The access token itself is not exposed by any owner-facing API without
    # an env token, so conflict is asserted on the exposed server-owned
    # fields (expires_at, scopes, grant metadata); access_token is sent too.
    cred = _granted_credential(client, normal_user_token_headers, type_)
    before = _metadata(client, normal_user_token_headers, cred["id"])

    update_credential(
        client,
        normal_user_token_headers,
        cred["id"],
        credential_data={
            "access_token": "ya29.attacker-stale",
            "expires_at": 1,
            "scope": "https://www.googleapis.com/auth/other",
            "granted_user_email": "other@example.com",
            "granted_at": 1,
        },
    )

    after = _metadata(client, normal_user_token_headers, cred["id"])
    assert after["user_email"] == GRANTED_EMAIL
    assert after["granted_at"] == GRANTED_AT
    assert after["expires_at"] == STORED_EXPIRES_AT
    assert after["scopes"] == before["scopes"]
