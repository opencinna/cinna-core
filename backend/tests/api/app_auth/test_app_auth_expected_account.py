"""App (mobile) auth: the expected-account hint (``login_hint``).

Mirror of the desktop surface; the behaviour lives in the shared service.
"""
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from app.core.config import settings
from tests.utils.desktop_auth import generate_pkce_pair
from tests.utils.user import create_random_user_with_headers

_BASE = f"{settings.API_V1_STR}/app-auth"
_REDIRECT = "cinna-mobile://oauth/callback"


def _authorize(client: TestClient, challenge: str, login_hint: str | None = None) -> str:
    params = {
        "redirect_uri": _REDIRECT,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "test-state",
        "device_name": "Test Phone",
        "platform": "ios",
    }
    if login_hint is not None:
        params["login_hint"] = login_hint
    r = client.get(f"{_BASE}/authorize", params=params, follow_redirects=False)
    assert r.status_code in (302, 307), r.text
    return parse_qs(urlparse(r.headers["location"]).query)["request"][0]


def _consent(client: TestClient, headers: dict[str, str], nonce: str, action: str):
    return client.post(
        f"{_BASE}/consent",
        headers=headers,
        json={"request_nonce": nonce, "action": action},
    )


def test_hinted_app_consent_wrong_account_refused_then_right_account_approves(
    client: TestClient,
) -> None:
    user_a, headers_a = create_random_user_with_headers(client)
    _user_b, headers_b = create_random_user_with_headers(client)
    verifier, challenge = generate_pkce_pair()
    nonce = _authorize(client, challenge, login_hint=f" {user_a['email'].upper()} ")

    r = client.get(f"{_BASE}/requests/{nonce}")
    assert r.status_code == 200, r.text
    assert r.json()["expected_email"] == user_a["email"].upper()

    r = _consent(client, headers_b, nonce, "approve")
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == "account_mismatch"

    r = _consent(client, headers_a, nonce, "approve")
    assert r.status_code == 200, r.text
    params = parse_qs(urlparse(r.json()["redirect_to"]).query)
    r = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "authorization_code",
            "client_id": params["client_id"][0],
            "code": params["code"][0],
            "redirect_uri": _REDIRECT,
            "code_verifier": verifier,
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["email"] == user_a["email"]


def test_hinted_app_consent_deny_by_wrong_account_allowed(client: TestClient) -> None:
    user_a, _ = create_random_user_with_headers(client)
    _user_b, headers_b = create_random_user_with_headers(client)
    _v, challenge = generate_pkce_pair()
    nonce = _authorize(client, challenge, login_hint=user_a["email"])

    r = _consent(client, headers_b, nonce, "deny")
    assert r.status_code == 200, r.text
    assert "error=access_denied" in r.json()["redirect_to"]


def test_unhinted_app_consent_unchanged_and_metadata_null(client: TestClient) -> None:
    _user_b, headers_b = create_random_user_with_headers(client)
    _v, challenge = generate_pkce_pair()
    nonce = _authorize(client, challenge)
    r = client.get(f"{_BASE}/requests/{nonce}")
    assert r.status_code == 200, r.text
    assert r.json()["expected_email"] is None
    assert _consent(client, headers_b, nonce, "approve").status_code == 200


def test_app_login_hint_too_long_rejected(client: TestClient) -> None:
    _v, challenge = generate_pkce_pair()
    r = client.get(
        f"{_BASE}/authorize",
        params={
            "redirect_uri": _REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "s",
            "device_name": "Phone",
            "login_hint": "a" * 256,
        },
        follow_redirects=False,
    )
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == "invalid_login_hint"
