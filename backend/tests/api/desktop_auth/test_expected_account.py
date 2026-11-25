"""Desktop auth: the expected-account hint (``login_hint``) on a consent request.

A client that is re-authenticating a known account passes ``login_hint`` to
/authorize. The consent approve is then refused for any other account with
403 ``account_mismatch`` -- without consuming the nonce, so the right account
can still approve it. Deny is never account-gated by the hint.
"""
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from app.core.config import settings
from tests.utils.desktop_auth import (
    exchange_code_for_tokens,
    generate_pkce_pair,
    get_authorization_code,
    initiate_authorize,
    list_desktop_clients,
    submit_consent,
)
from tests.utils.user import create_random_user_with_headers

_BASE = f"{settings.API_V1_STR}/desktop-auth"


def _consent(client: TestClient, headers: dict[str, str], nonce: str, action: str):
    return client.post(
        f"{_BASE}/consent",
        headers=headers,
        json={"request_nonce": nonce, "action": action},
    )


def test_hinted_consent_approved_by_expected_account(client: TestClient) -> None:
    """Hint in other case with surrounding spaces still matches; tokens are A's."""
    user_a, headers_a = create_random_user_with_headers(client)
    verifier, challenge = generate_pkce_pair()
    nonce = initiate_authorize(
        client, code_challenge=challenge, login_hint=f"  {user_a['email'].upper()} "
    )

    result = submit_consent(client, headers_a, nonce, action="approve")
    params = parse_qs(urlparse(result["redirect_to"]).query)
    tokens = exchange_code_for_tokens(
        client, params["client_id"][0], params["code"][0], verifier
    )
    assert tokens["email"] == user_a["email"]


def test_hinted_consent_refused_for_other_account_and_nonce_survives(
    client: TestClient,
) -> None:
    user_a, headers_a = create_random_user_with_headers(client)
    _user_b, headers_b = create_random_user_with_headers(client)
    verifier, challenge = generate_pkce_pair()
    nonce = initiate_authorize(
        client, code_challenge=challenge, login_hint=user_a["email"]
    )

    r = _consent(client, headers_b, nonce, "approve")
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == "account_mismatch"

    # Nonce is still pending and nothing was registered for B.
    assert client.get(f"{_BASE}/requests/{nonce}").status_code == 200
    assert list_desktop_clients(client, headers_b) == []

    # The right account approves the same nonce.
    result = submit_consent(client, headers_a, nonce, action="approve")
    params = parse_qs(urlparse(result["redirect_to"]).query)
    tokens = exchange_code_for_tokens(
        client, params["client_id"][0], params["code"][0], verifier
    )
    assert tokens["email"] == user_a["email"]


def test_hinted_consent_deny_by_other_account_allowed(client: TestClient) -> None:
    user_a, _headers_a = create_random_user_with_headers(client)
    _user_b, headers_b = create_random_user_with_headers(client)
    _v, challenge = generate_pkce_pair()
    nonce = initiate_authorize(
        client, code_challenge=challenge, login_hint=user_a["email"]
    )

    result = submit_consent(client, headers_b, nonce, action="deny")
    assert "error=access_denied" in result["redirect_to"]


def test_hinted_named_client_wrong_account_approve_is_account_mismatch(
    client: TestClient,
) -> None:
    """Ordering pin: account_mismatch precedes the client ownership check on
    approve; deny by the wrong account still hits the ownership rule."""
    user_a, headers_a = create_random_user_with_headers(client)
    _user_b, headers_b = create_random_user_with_headers(client)
    _v, challenge = generate_pkce_pair()
    get_authorization_code(
        client, headers_a, code_challenge=challenge, device_name="A Device"
    )
    client_id = next(
        c["client_id"]
        for c in list_desktop_clients(client, headers_a)
        if c["device_name"] == "A Device"
    )

    _v2, challenge2 = generate_pkce_pair()
    nonce = initiate_authorize(
        client,
        code_challenge=challenge2,
        existing_client_id=client_id,
        device_name=None,
        login_hint=user_a["email"],
    )

    r = _consent(client, headers_b, nonce, "approve")
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == "account_mismatch"

    r = _consent(client, headers_b, nonce, "deny")
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == "client_not_found_or_forbidden"

    result = submit_consent(client, headers_a, nonce, action="approve")
    assert "code=" in result["redirect_to"]


def test_requests_metadata_exposes_expected_email(client: TestClient) -> None:
    user_a, _ = create_random_user_with_headers(client)
    _v, challenge = generate_pkce_pair()
    hinted = initiate_authorize(
        client, code_challenge=challenge, login_hint=f"  {user_a['email'].upper()}  "
    )
    r = client.get(f"{_BASE}/requests/{hinted}")
    assert r.status_code == 200, r.text
    # Stored trimmed, case preserved.
    assert r.json()["expected_email"] == user_a["email"].upper()

    _v2, challenge2 = generate_pkce_pair()
    plain = initiate_authorize(client, code_challenge=challenge2)
    r = client.get(f"{_BASE}/requests/{plain}")
    assert r.status_code == 200, r.text
    assert "expected_email" in r.json()
    assert r.json()["expected_email"] is None


def test_login_hint_validation(client: TestClient) -> None:
    _user_b, headers_b = create_random_user_with_headers(client)

    # Empty and whitespace-only hints behave as no hint.
    for blank in ("", "   "):
        _v, challenge = generate_pkce_pair()
        nonce = initiate_authorize(client, code_challenge=challenge, login_hint=blank)
        assert client.get(f"{_BASE}/requests/{nonce}").json()["expected_email"] is None
        assert _consent(client, headers_b, nonce, "approve").status_code == 200

    def authorize(hint: str):
        _v, challenge = generate_pkce_pair()
        return client.get(
            f"{_BASE}/authorize",
            params={
                "redirect_uri": "http://localhost:19836/callback",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "s",
                "device_name": "Dev",
                "login_hint": hint,
            },
            follow_redirects=False,
        )

    r = authorize("a" * 256)
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == "invalid_login_hint"
    # Length is measured after trimming.
    assert authorize(" " + "a" * 255 + " ").status_code in (302, 307)
    assert authorize("a" * 255).status_code in (302, 307)


def test_unhinted_consent_unchanged(client: TestClient) -> None:
    _user_b, headers_b = create_random_user_with_headers(client)
    _v, challenge = generate_pkce_pair()
    nonce = initiate_authorize(client, code_challenge=challenge)
    assert _consent(client, headers_b, nonce, "approve").status_code == 200


def test_expired_or_used_hinted_nonce_reports_invalid_not_mismatch(
    client: TestClient,
) -> None:
    user_a, headers_a = create_random_user_with_headers(client)
    _user_b, headers_b = create_random_user_with_headers(client)
    _v, challenge = generate_pkce_pair()
    nonce = initiate_authorize(
        client, code_challenge=challenge, login_hint=user_a["email"]
    )
    submit_consent(client, headers_a, nonce, action="approve")

    r = _consent(client, headers_b, nonce, "approve")
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == "invalid_or_expired_request"
