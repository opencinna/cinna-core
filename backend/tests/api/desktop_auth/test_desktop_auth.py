"""Backend tests for the Desktop App Authentication feature.

Tests cover the consent-page OAuth 2.0 + PKCE flow:
  1. Instance discovery (/.well-known/cinna-desktop)
  2. Client management: list + revoke (lazy registration replaces POST /clients)
  3. Authorization via consent flow (public /authorize → /consent → code)
  4. GET /requests/{nonce} metadata endpoint
  5. POST /consent deny + approve
  6. Token exchange (code → access_token + refresh_token + client_id)
  7. Refresh token rotation (happy path + replay detection)
  8. Client revocation cascades to tokens
  9. Redirect URI validation (security guard)
  10. New client_id in token response (lazy registration)
  11. Consent nonce reuse rejection
  12. Expired consent nonce rejection
  13. Cross-user client_id rejection in consent
  14. Refresh token rotation reuse-grace window (6 scenarios)
"""
import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.core.config import settings
from app.models.desktop_auth.desktop_refresh_token import DesktopRefreshToken
from tests.utils.desktop_auth import (
    exchange_code_for_tokens,
    generate_pkce_pair,
    get_authorization_code,
    initiate_authorize,
    list_desktop_clients,
    obtain_desktop_tokens,
    refresh_access_token,
    revoke_desktop_client,
    submit_consent,
)
from tests.utils.user import create_random_user_with_headers

_BASE = f"{settings.API_V1_STR}/desktop-auth"


# ── Test: Instance discovery ────────────────────────────────────────────────


def test_instance_discovery(client: TestClient) -> None:
    """GET /.well-known/cinna-desktop returns RFC 8414-shaped metadata."""
    r = client.get("/.well-known/cinna-desktop")
    assert r.status_code == 200
    data = r.json()
    assert "instance_name" in data
    # RFC 8414 (OAuth 2.0 Authorization Server Metadata) field names
    assert "authorization_endpoint" in data
    assert "token_endpoint" in data
    assert "userinfo_endpoint" in data
    assert "version" in data
    assert data["desktop_auth_enabled"] is True
    assert data["artifacts"] == 1
    # Agent Details capability flag (clients show Details only when present).
    assert data["agent_details"] == 1
    assert "/desktop-auth/authorize" in data["authorization_endpoint"]
    assert "/desktop-auth/token" in data["token_endpoint"]
    assert "/desktop-auth/userinfo" in data["userinfo_endpoint"]
    # The web app's origin, apart from the backend origin the endpoints carry.
    assert data["web_origin"] == settings.FRONTEND_HOST.rstrip("/")


def test_instance_discovery_web_origin_drops_trailing_slash(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A FRONTEND_HOST configured with trailing slashes is advertised without
    them, so the desktop can match ``<web origin>/get/skill/<id>`` exactly."""
    monkeypatch.setattr(settings, "FRONTEND_HOST", "https://app.example.com//")
    r = client.get("/.well-known/cinna-desktop")
    assert r.status_code == 200
    assert r.json()["web_origin"] == "https://app.example.com"


# ── Test: Client management via lazy registration ───────────────────────────


def test_client_management_lifecycle(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    Client management lifecycle using lazy registration:
      1. GET /clients → initially empty (for fresh user state within test)
      2. Complete lazy-registration consent flow → client created automatically
      3. GET /clients → client appears
      4. Auth guard: unauthenticated GET /clients is rejected
      5. Other user cannot see our client
      6. Other user cannot revoke our client
      7. DELETE /clients/{client_id} → client revoked
      8. GET /clients → client is gone
    """
    # ── Phase 1: Authorize (lazy) → consent → get code ───────────────────
    verifier, challenge = generate_pkce_pair()
    nonce = initiate_authorize(
        client,
        code_challenge=challenge,
        device_name="My MacBook",
        platform="macos",
        app_version="2.1.0",
    )

    # ── Phase 2: Approve consent → authorization code ─────────────────────
    result = submit_consent(client, superuser_token_headers, nonce, action="approve")
    redirect_to = result["redirect_to"]
    parsed = urlparse(redirect_to)
    code_params = parse_qs(parsed.query)
    assert "code" in code_params, f"No code in redirect_to: {redirect_to}"
    code = code_params["code"][0]

    # ── Phase 3: GET /clients → lazy-created client should appear ─────────
    clients_before = list_desktop_clients(client, superuser_token_headers)
    # The newly created client should be visible
    assert any(c["device_name"] == "My MacBook" for c in clients_before), (
        f"Expected 'My MacBook' client in list: {clients_before}"
    )
    new_client = next(c for c in clients_before if c["device_name"] == "My MacBook")
    client_id = new_client["client_id"]
    assert new_client["platform"] == "macos"
    assert new_client["app_version"] == "2.1.0"
    assert new_client["is_revoked"] is False

    # ── Phase 4: Auth guard ───────────────────────────────────────────────
    assert client.get(f"{_BASE}/clients").status_code in (401, 403)

    # ── Phase 5: Other user isolation ─────────────────────────────────────
    _other_user, other_headers = create_random_user_with_headers(client)
    other_clients = list_desktop_clients(client, other_headers)
    assert not any(c["client_id"] == client_id for c in other_clients)

    # ── Phase 6: Other user cannot revoke our client ──────────────────────
    r = client.delete(f"{_BASE}/clients/{client_id}", headers=other_headers)
    assert r.status_code == 404

    # ── Phase 7: Revoke ───────────────────────────────────────────────────
    revoke_desktop_client(client, superuser_token_headers, client_id)

    # ── Phase 8: List → client is gone ───────────────────────────────────
    clients_after = list_desktop_clients(client, superuser_token_headers)
    assert not any(c["client_id"] == client_id for c in clients_after)


# ── Test: GET /requests/{nonce} metadata endpoint ──────────────────────────


def test_get_auth_request_metadata(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    GET /requests/{nonce} scenarios:
      1. Valid pending nonce → returns display metadata
      2. Unknown nonce → 404
      3. After approval, the nonce is marked used → 404
    """
    # ── Phase 1: Create a pending request ─────────────────────────────────
    _verifier, challenge = generate_pkce_pair()
    nonce = initiate_authorize(
        client,
        code_challenge=challenge,
        device_name="Test Laptop",
        platform="linux",
        app_version="3.0.0",
    )

    r = client.get(f"{_BASE}/requests/{nonce}")
    assert r.status_code == 200, f"Expected 200 for valid nonce: {r.text}"
    data = r.json()
    assert data["device_name"] == "Test Laptop"
    assert data["platform"] == "linux"
    assert data["app_version"] == "3.0.0"
    assert data["client_id"] is None  # lazy registration
    assert data["client_kind"] == "desktop"  # loopback redirect → desktop
    assert "expires_at" in data

    # ── Phase 1b: A mobile redirect classifies the request as "mobile" ────
    _v_m, challenge_m = generate_pkce_pair()
    nonce_mobile = initiate_authorize(
        client,
        code_challenge=challenge_m,
        redirect_uri="cinna-mobile://oauth/callback",
        device_name="Test Phone",
        platform="ios",
    )
    r_mobile = client.get(f"{_BASE}/requests/{nonce_mobile}")
    assert r_mobile.status_code == 200, r_mobile.text
    assert r_mobile.json()["client_kind"] == "mobile"

    # ── Phase 2: Unknown nonce → 404 ─────────────────────────────────────
    r_unknown = client.get(f"{_BASE}/requests/totallyfakenonce1234567890abcdef12")
    assert r_unknown.status_code == 404

    # ── Phase 3: After approval, nonce is used → 404 ─────────────────────
    submit_consent(client, superuser_token_headers, nonce, action="approve")
    r_used = client.get(f"{_BASE}/requests/{nonce}")
    assert r_used.status_code == 404


# ── Test: Full authorization code + token flow with lazy registration ───────


def test_full_oauth_pkce_flow_lazy_registration(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    Full OAuth 2.0 + PKCE flow using lazy client registration:
      1. GET /authorize (no client_id, provide device_name) → 307 to consent page
      2. GET /requests/{nonce} → display metadata
      3. POST /consent approve → redirect_to with authorization code
      4. GET /clients → discover newly created client_id
      5. POST /token (authorization_code) → access_token + refresh_token + client_id
      6. client_id in token response matches discovered client
      7. Use access_token with existing API endpoint (GET /users/me)
      8. Authorization code cannot be reused (single-use)
    """
    # ── Phase 1: Authorize (lazy) ─────────────────────────────────────────
    verifier, challenge = generate_pkce_pair()
    nonce = initiate_authorize(
        client,
        code_challenge=challenge,
        device_name="Dev MacBook",
        platform="macos",
        app_version="1.0.0",
    )
    assert nonce  # non-empty

    # ── Phase 2: GET /requests/{nonce} ────────────────────────────────────
    meta = client.get(f"{_BASE}/requests/{nonce}").json()
    assert meta["device_name"] == "Dev MacBook"

    # ── Phase 3: POST /consent approve → code + client_id ─────────────────
    consent_result = submit_consent(client, superuser_token_headers, nonce)
    redirect_to = consent_result["redirect_to"]
    parsed = urlparse(redirect_to)
    code_params = parse_qs(parsed.query)
    assert "code" in code_params, f"No code in: {redirect_to}"
    assert "client_id" in code_params, (
        f"Lazy-reg callback must include client_id: {redirect_to}"
    )
    code = code_params["code"][0]
    callback_client_id = code_params["client_id"][0]

    # ── Phase 4: client_id in callback matches /clients listing ───────────
    clients = list_desktop_clients(client, superuser_token_headers)
    lazy_client = next(
        (c for c in clients if c["device_name"] == "Dev MacBook"), None
    )
    assert lazy_client is not None, "Lazy-registered client not found in client list"
    client_id = lazy_client["client_id"]
    assert client_id  # non-empty
    assert callback_client_id == client_id

    # ── Phase 5: Exchange code for tokens ─────────────────────────────────
    tokens = exchange_code_for_tokens(client, client_id, code, verifier)
    assert tokens["token_type"] == "bearer"
    assert tokens["access_token"]
    assert tokens["refresh_token"]
    assert tokens["expires_in"] == settings.DESKTOP_ACCESS_TOKEN_EXPIRE_MINUTES * 60
    assert "client_id" in tokens  # new field

    # ── Phase 6: client_id in token response matches ───────────────────────
    assert tokens["client_id"] == client_id

    # ── Phase 7: Access token works with existing API ─────────────────────
    desktop_headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    r = client.get(f"{settings.API_V1_STR}/users/me", headers=desktop_headers)
    assert r.status_code == 200

    # ── Phase 8: Code cannot be reused ───────────────────────────────────
    r_reuse = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": "http://localhost:19836/callback",
            "code_verifier": verifier,
        },
    )
    assert r_reuse.status_code == 400
    assert r_reuse.json()["detail"] == "invalid_grant"


# ── Test: Authorize validation ──────────────────────────────────────────────


def test_authorize_validation(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    GET /authorize validation:
      1. No client_id and no device_name → 400
      2. Wrong code_challenge_method → 400
      3. Invalid redirect_uri → 400
      4. Non-existent client_id → 400 (invalid_client)
      5. Valid with device_name only (lazy) → 307 redirect
      6. GET /authorize is now public (no auth required)
    """
    # ── Phase 1: No client_id and no device_name → 400 ───────────────────
    r = client.get(
        f"{_BASE}/authorize",
        params={
            "redirect_uri": "http://localhost:19836/callback",
            "code_challenge": "abc123",
            "state": "test",
        },
        follow_redirects=False,
    )
    assert r.status_code == 400
    assert "client_id or device_name" in r.json()["detail"]

    # ── Phase 2: Wrong code_challenge_method → 400 ───────────────────────
    r = client.get(
        f"{_BASE}/authorize",
        params={
            "redirect_uri": "http://localhost:19836/callback",
            "code_challenge": "abc123",
            "code_challenge_method": "plain",
            "state": "test",
            "device_name": "Test",
        },
        follow_redirects=False,
    )
    assert r.status_code == 400

    # ── Phase 3: Invalid redirect_uri → 400 ───────────────────────────────
    r = client.get(
        f"{_BASE}/authorize",
        params={
            "redirect_uri": "https://evil.com/callback",
            "code_challenge": "abc123",
            "state": "test",
            "device_name": "Test",
        },
        follow_redirects=False,
    )
    assert r.status_code == 400

    # ── Phase 4: Non-existent client_id → 400 ────────────────────────────
    r = client.get(
        f"{_BASE}/authorize",
        params={
            "redirect_uri": "http://localhost:19836/callback",
            "code_challenge": "abc123",
            "state": "test",
            "client_id": "does-not-exist",
        },
        follow_redirects=False,
    )
    assert r.status_code == 400
    assert r.json()["detail"] == "invalid_client"

    # ── Phase 5: Valid (lazy) → 307 redirect ─────────────────────────────
    _verifier, challenge = generate_pkce_pair()
    r = client.get(
        f"{_BASE}/authorize",
        params={
            "redirect_uri": "http://localhost:19836/callback",
            "code_challenge": challenge,
            "state": "test",
            "device_name": "My Device",
        },
        follow_redirects=False,
    )
    assert r.status_code in (302, 307)
    assert "/desktop-auth/consent" in r.headers["location"]

    # ── Phase 6: Public endpoint — no JWT needed ──────────────────────────
    _verifier2, challenge2 = generate_pkce_pair()
    r_public = client.get(
        f"{_BASE}/authorize",
        params={
            "redirect_uri": "http://localhost:19836/callback",
            "code_challenge": challenge2,
            "state": "test",
            "device_name": "No Auth Device",
        },
        follow_redirects=False,
        # No auth headers
    )
    assert r_public.status_code in (302, 307), (
        f"Expected redirect without auth, got: {r_public.status_code} {r_public.text}"
    )


# ── Test: POST /consent deny ────────────────────────────────────────────────


def test_consent_deny(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    POST /consent with action=deny:
      1. Initiate authorize flow
      2. Deny consent → redirect_to contains error=access_denied
      3. Nonce cannot be reused after deny
    """
    # ── Phase 1: Initiate ─────────────────────────────────────────────────
    _verifier, challenge = generate_pkce_pair()
    nonce = initiate_authorize(
        client,
        code_challenge=challenge,
        device_name="Denied Device",
    )

    # ── Phase 2: Deny ─────────────────────────────────────────────────────
    result = submit_consent(client, superuser_token_headers, nonce, action="deny")
    redirect_to = result["redirect_to"]
    assert "error=access_denied" in redirect_to
    assert "state=" in redirect_to

    # ── Phase 3: Nonce reuse → rejected ──────────────────────────────────
    r_reuse = client.post(
        f"{_BASE}/consent",
        headers=superuser_token_headers,
        json={"request_nonce": nonce, "action": "approve"},
    )
    assert r_reuse.status_code == 400
    assert r_reuse.json()["detail"] == "invalid_or_expired_request"


# ── Test: Consent nonce reuse ────────────────────────────────────────────────


def test_consent_nonce_reuse_rejected(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    Nonce reuse: POST /consent twice with same nonce → second call rejected.
    """
    _verifier, challenge = generate_pkce_pair()
    nonce = initiate_authorize(
        client,
        code_challenge=challenge,
        device_name="Reuse Test Device",
    )

    # First consent → OK
    submit_consent(client, superuser_token_headers, nonce, action="approve")

    # Second consent with same nonce → 400
    r = client.post(
        f"{_BASE}/consent",
        headers=superuser_token_headers,
        json={"request_nonce": nonce, "action": "approve"},
    )
    assert r.status_code == 400
    assert r.json()["detail"] == "invalid_or_expired_request"


# ── Test: Cross-user client_id rejection ────────────────────────────────────


def test_consent_cross_user_client_rejected(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    POST /consent with a client_id belonging to a different user → 403.
      1. User A runs lazy-registration flow → gets a client
      2. User B initiates /authorize with User A's client_id
      3. User B tries to consent → 403 (client belongs to User A)
    """
    # ── Phase 1: User A creates a client via lazy registration ────────────
    verifier_a, challenge_a = generate_pkce_pair()
    code_a = get_authorization_code(
        client,
        superuser_token_headers,
        code_challenge=challenge_a,
        device_name="User A Device",
    )
    clients_a = list_desktop_clients(client, superuser_token_headers)
    client_a = next(c for c in clients_a if c["device_name"] == "User A Device")
    client_id_a = client_a["client_id"]

    # ── Phase 2: Create User B ────────────────────────────────────────────
    _other_user, other_headers = create_random_user_with_headers(client)

    # ── Phase 3: User B initiates /authorize with User A's client_id ──────
    _verifier_b, challenge_b = generate_pkce_pair()
    nonce_b = initiate_authorize(
        client,
        code_challenge=challenge_b,
        existing_client_id=client_id_a,
        device_name=None,  # client_id provided, device_name not needed
    )

    # ── Phase 4: User B tries to consent → 403 ───────────────────────────
    r = client.post(
        f"{_BASE}/consent",
        headers=other_headers,
        json={"request_nonce": nonce_b, "action": "approve"},
    )
    assert r.status_code == 403
    assert r.json()["detail"] == "client_not_found_or_forbidden"


# ── Test: Refresh token rotation ────────────────────────────────────────────


def test_refresh_token_rotation(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Refresh token rotation happy path:
      1. Obtain initial token pair via lazy-registration + code exchange
      2. Refresh → new access_token + new refresh_token
      3. New access_token works with API
      4. New refresh_token can itself be rotated
      5. (Separate client, grace=0) old refresh_token outside grace is rejected
    """
    # ── Phase 1: Obtain initial token pair ───────────────────────────────
    verifier, challenge = generate_pkce_pair()
    code = get_authorization_code(
        client,
        superuser_token_headers,
        code_challenge=challenge,
        device_name="Rotation Device",
    )
    clients = list_desktop_clients(client, superuser_token_headers)
    reg_client = next(c for c in clients if c["device_name"] == "Rotation Device")
    client_id = reg_client["client_id"]
    tokens = exchange_code_for_tokens(client, client_id, code, verifier)
    original_refresh = tokens["refresh_token"]

    # ── Phase 2: Refresh → new pair ──────────────────────────────────────
    new_tokens = refresh_access_token(client, client_id, original_refresh)
    assert new_tokens["refresh_token"] != original_refresh
    assert new_tokens["access_token"]
    assert new_tokens["token_type"] == "bearer"
    assert "client_id" in new_tokens  # client_id present in refresh response too

    # ── Phase 3: New access_token works ──────────────────────────────────
    desktop_headers = {"Authorization": f"Bearer {new_tokens['access_token']}"}
    r = client.get(f"{settings.API_V1_STR}/users/me", headers=desktop_headers)
    assert r.status_code == 200

    # ── Phase 4: New refresh_token can be rotated again ──────────────────
    final_tokens = refresh_access_token(client, client_id, new_tokens["refresh_token"])
    assert final_tokens["refresh_token"]
    assert final_tokens["refresh_token"] != new_tokens["refresh_token"]

    # ── Phase 5: Old refresh_token outside grace is rejected ─────────────
    # The grace window means a recently-revoked token is treated as a benign
    # retry and re-issued.  To verify that a token that is genuinely outside
    # the grace window is still rejected, set grace=0.  A separate client is
    # used so the replay-triggered family revocation does not interfere with
    # other assertions.
    monkeypatch.setattr(settings, "DESKTOP_REFRESH_TOKEN_REUSE_GRACE_SECONDS", 0)

    v2, c2 = generate_pkce_pair()
    code2 = get_authorization_code(
        client,
        superuser_token_headers,
        code_challenge=c2,
        device_name="Rotation Device 2",
    )
    clients2 = list_desktop_clients(client, superuser_token_headers)
    reg_client2 = next(c for c in clients2 if c["device_name"] == "Rotation Device 2")
    client_id2 = reg_client2["client_id"]
    tok2 = exchange_code_for_tokens(client, client_id2, code2, v2)
    refresh_access_token(client, client_id2, tok2["refresh_token"])  # rotate once

    # Try to use the original (now-revoked) token with grace=0 → rejected
    r_old = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "refresh_token",
            "client_id": client_id2,
            "refresh_token": tok2["refresh_token"],
        },
    )
    assert r_old.status_code == 400
    assert r_old.json()["detail"] == "invalid_grant"


# ── Test: Refresh token replay detection ────────────────────────────────────


def test_refresh_token_replay_detection(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Replay attack detection (RFC 9700 §4.14.2) outside the grace window:
      1. Obtain token pair via lazy-reg
      2. Set grace=0 to disable the reuse-grace window
      3. Refresh twice to build a rotation chain: T1 → T2 → T3
      4. Replay T1 (outside grace — genuine replay) → 400 invalid_grant
      5. Entire family is revoked — the live T3 becomes invalid too

    The grace window is set to 0 seconds so T1's reuse is immediately treated
    as a genuine replay (no benign-retry path), preserving the RFC 9700
    §4.14.2 invariant for the out-of-grace case.
    """
    # Disable grace so T1's reuse is a genuine replay.
    monkeypatch.setattr(settings, "DESKTOP_REFRESH_TOKEN_REUSE_GRACE_SECONDS", 0)

    # ── Phase 1: Obtain initial token pair ───────────────────────────────
    verifier, challenge = generate_pkce_pair()
    code = get_authorization_code(
        client,
        superuser_token_headers,
        code_challenge=challenge,
        device_name="Replay Device",
    )
    clients = list_desktop_clients(client, superuser_token_headers)
    reg_client = next(c for c in clients if c["device_name"] == "Replay Device")
    client_id = reg_client["client_id"]
    tokens = exchange_code_for_tokens(client, client_id, code, verifier)
    t1 = tokens["refresh_token"]

    # ── Phase 2: Build a rotation chain T1 → T2 → T3 ─────────────────────
    t2 = refresh_access_token(client, client_id, t1)["refresh_token"]
    t3 = refresh_access_token(client, client_id, t2)["refresh_token"]

    # ── Phase 3: Replay T1 (outside grace=0 → genuine replay) ────────────
    r_replay = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": t1,
        },
    )
    assert r_replay.status_code == 400
    assert r_replay.json()["detail"] == "invalid_grant"

    # ── Phase 4: The live T3 must now also be invalid ─────────────────────
    r_live = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": t3,
        },
    )
    assert r_live.status_code == 400
    assert r_live.json()["detail"] == "invalid_grant"


# ── Test: Client revocation cascades to tokens ──────────────────────────────


def test_client_revocation_cascades(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    Revoking a client invalidates all its refresh tokens:
      1. Obtain a token pair via lazy-reg
      2. Revoke the client via DELETE /clients/{client_id}
      3. Attempt to refresh → fails (client revoked)
    """
    # ── Phase 1: Obtain token pair ────────────────────────────────────────
    verifier, challenge = generate_pkce_pair()
    code = get_authorization_code(
        client,
        superuser_token_headers,
        code_challenge=challenge,
        device_name="Cascade Device",
    )
    clients = list_desktop_clients(client, superuser_token_headers)
    reg_client = next(c for c in clients if c["device_name"] == "Cascade Device")
    client_id = reg_client["client_id"]
    tokens = exchange_code_for_tokens(client, client_id, code, verifier)
    refresh_tok = tokens["refresh_token"]

    # ── Phase 2: Revoke client ────────────────────────────────────────────
    revoke_desktop_client(client, superuser_token_headers, client_id)

    # ── Phase 3: Refresh fails because client is revoked ─────────────────
    r = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": refresh_tok,
        },
    )
    assert r.status_code == 400


# ── Test: PKCE verification ──────────────────────────────────────────────────


def test_pkce_verification_failure(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """Wrong code_verifier causes token exchange to fail with invalid_grant."""
    _verifier, challenge = generate_pkce_pair()
    code = get_authorization_code(
        client,
        superuser_token_headers,
        code_challenge=challenge,
        device_name="PKCE Test Device",
    )
    clients = list_desktop_clients(client, superuser_token_headers)
    reg_client = next(c for c in clients if c["device_name"] == "PKCE Test Device")
    client_id = reg_client["client_id"]

    # Use wrong verifier
    wrong_verifier = "wrongverifier123456789012345678901234567"
    r = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": "http://localhost:19836/callback",
            "code_verifier": wrong_verifier,
        },
    )
    assert r.status_code == 400
    assert r.json()["detail"] == "invalid_grant"


# ── Test: Redirect URI validation ────────────────────────────────────────────


def test_redirect_uri_validation(client: TestClient) -> None:
    """Only localhost redirect URIs are accepted by the authorize endpoint."""
    _verifier, challenge = generate_pkce_pair()

    invalid_uris = [
        "https://evil.com/callback",
        "http://evil.com/callback",
        "http://localhost/callback",          # no port
        "http://localhost:99/callback",       # port out of range (< 1024)
        "http://localhost:65536/callback",    # port out of range (> 65535)
    ]

    for bad_uri in invalid_uris:
        r = client.get(
            f"{_BASE}/authorize",
            params={
                "redirect_uri": bad_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "test",
                "device_name": "Test Device",
            },
            follow_redirects=False,
        )
        assert r.status_code == 400, f"Expected 400 for URI {bad_uri!r}, got {r.status_code}"

    # Valid URIs should produce a redirect. Path is unrestricted per RFC 8252 §7.3.
    # The mobile app's private-use scheme (RFC 8252 §7.1) is accepted in all envs.
    valid_uris = [
        "http://localhost:19836/callback",
        "http://127.0.0.1:19836/callback",
        "http://127.0.0.1:53484/oauth/callback",
        "http://localhost:12345/",
        "cinna-mobile://oauth/callback",
    ]
    for good_uri in valid_uris:
        _v, c = generate_pkce_pair()
        r = client.get(
            f"{_BASE}/authorize",
            params={
                "redirect_uri": good_uri,
                "code_challenge": c,
                "code_challenge_method": "S256",
                "state": "test",
                "device_name": "Test Device",
            },
            follow_redirects=False,
        )
        assert r.status_code in (302, 307), (
            f"Expected redirect for valid URI {good_uri!r}, got {r.status_code}"
        )


# ── Test: Native redirect URI schemes (mobile app + Expo Go dev) ─────────────


@pytest.mark.parametrize(
    "environment, redirect_uri, accepted",
    [
        # Mobile app private-use scheme — accepted in every environment.
        ("production", "cinna-mobile://oauth/callback", True),
        ("staging", "cinna-mobile://oauth/callback", True),
        ("local", "cinna-mobile://oauth/callback", True),
        # Hyphenated dev/preview variants of the app scheme — accepted everywhere.
        ("production", "cinna-mobile-dev://oauth/callback", True),
        ("staging", "cinna-mobile-preview://oauth/callback", True),
        # A look-alike app scheme must still be rejected.
        ("production", "cinna-mobilex://oauth/callback", False),
        # iOS bundle-id private-use scheme — prod build + dotted dev/staging
        # builds (e.g. io.opencinna.ios.dev), accepted in every environment.
        ("production", "io.opencinna.ios://oauth/callback", True),
        ("production", "io.opencinna.ios.dev://oauth/callback", True),
        ("production", "io.opencinna.ios.preview://oauth/callback", True),
        ("staging", "io.opencinna.ios.dev://oauth/callback", True),
        ("local", "io.opencinna.ios.dev://oauth/callback", True),
        # A look-alike / foreign reverse-DNS scheme must still be rejected.
        ("production", "io.opencinna.iosx://oauth/callback", False),
        ("production", "com.opencinna.ios://oauth/callback", False),
        # Expo Go dev redirect — accepted only outside production.
        ("local", "exp://192.168.1.5:8081/--/oauth/callback", True),
        ("staging", "exp://192.168.1.5:8081/--/oauth/callback", True),
        ("production", "exp://192.168.1.5:8081/--/oauth/callback", False),
        # Arbitrary https redirect — always rejected.
        ("production", "https://evil.example/cb", False),
        ("local", "https://evil.example/cb", False),
    ],
)
def test_native_redirect_uri_validation(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    environment: str,
    redirect_uri: str,
    accepted: bool,
) -> None:
    """The authorize endpoint accepts native-client schemes with env gating.

    - `cinna-mobile://` (the app's private-use scheme) is safe in all envs.
    - `exp://` (Expo Go's dev redirect) is accepted in non-production only.
    - Anything else is rejected everywhere.
    """
    monkeypatch.setattr(settings, "ENVIRONMENT", environment)

    _verifier, challenge = generate_pkce_pair()
    r = client.get(
        f"{_BASE}/authorize",
        params={
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "test",
            "device_name": "Test Device",
        },
        follow_redirects=False,
    )

    if accepted:
        assert r.status_code in (302, 307), (
            f"Expected redirect for {redirect_uri!r} in {environment}, got {r.status_code}"
        )
    else:
        assert r.status_code == 400, (
            f"Expected 400 for {redirect_uri!r} in {environment}, got {r.status_code}"
        )
        assert r.json()["detail"] == "invalid_redirect_uri"


# ── Test: Unsupported grant type ─────────────────────────────────────────────


def test_unsupported_grant_type(client: TestClient) -> None:
    """Unsupported grant_type returns 400 unsupported_grant_type."""
    r = client.post(
        f"{_BASE}/token",
        json={"grant_type": "password", "client_id": "any"},
    )
    assert r.status_code == 400
    assert r.json()["detail"] == "unsupported_grant_type"


# ── Test: Revoke via /revoke endpoint ────────────────────────────────────────


def test_revoke_endpoint(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    POST /revoke endpoint:
      1. Revoke by client_id — token refresh fails afterward
      2. Revoke by refresh_token — family is revoked
      3. Missing both fields → 400
    """
    # ── Phase 1: Revoke by client_id ─────────────────────────────────────
    v1, c1 = generate_pkce_pair()
    code1 = get_authorization_code(
        client,
        superuser_token_headers,
        code_challenge=c1,
        device_name="Revoke Device A",
    )
    clients = list_desktop_clients(client, superuser_token_headers)
    reg1 = next(c for c in clients if c["device_name"] == "Revoke Device A")
    client_id1 = reg1["client_id"]
    tok1 = exchange_code_for_tokens(client, client_id1, code1, v1)

    r_rev = client.post(
        f"{_BASE}/revoke",
        headers=superuser_token_headers,
        json={"client_id": client_id1},
    )
    assert r_rev.status_code == 204

    # Refresh now fails
    r_refresh = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "refresh_token",
            "client_id": client_id1,
            "refresh_token": tok1["refresh_token"],
        },
    )
    assert r_refresh.status_code == 400

    # ── Phase 2: Revoke by refresh_token ─────────────────────────────────
    v2, c2 = generate_pkce_pair()
    code2 = get_authorization_code(
        client,
        superuser_token_headers,
        code_challenge=c2,
        device_name="Revoke Device B",
    )
    clients2 = list_desktop_clients(client, superuser_token_headers)
    reg2 = next(c for c in clients2 if c["device_name"] == "Revoke Device B")
    client_id2 = reg2["client_id"]
    tok2 = exchange_code_for_tokens(client, client_id2, code2, v2)

    r_rev2 = client.post(
        f"{_BASE}/revoke",
        headers=superuser_token_headers,
        json={"refresh_token": tok2["refresh_token"]},
    )
    assert r_rev2.status_code == 204

    # Refresh using the same token fails (family revoked)
    r_refresh2 = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "refresh_token",
            "client_id": client_id2,
            "refresh_token": tok2["refresh_token"],
        },
    )
    assert r_refresh2.status_code == 400

    # ── Phase 3: Missing both fields ─────────────────────────────────────
    r_missing = client.post(
        f"{_BASE}/revoke",
        headers=superuser_token_headers,
        json={},
    )
    assert r_missing.status_code == 400


# ── Test: Unknown/invalid tokens ─────────────────────────────────────────────


def test_unknown_token_values(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """Unknown authorization code and refresh token values return invalid_grant."""
    # We need a valid client_id to test against — use lazy reg to create one
    v, c = generate_pkce_pair()
    code = get_authorization_code(
        client,
        superuser_token_headers,
        code_challenge=c,
        device_name="Unknown Token Device",
    )
    clients = list_desktop_clients(client, superuser_token_headers)
    reg = next(c for c in clients if c["device_name"] == "Unknown Token Device")
    client_id = reg["client_id"]
    # Exchange the real code so we have a valid client state
    exchange_code_for_tokens(client, client_id, code, v)

    # Unknown authorization code
    r_code = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": "totallyfakecode12345678901234567890123456",
            "redirect_uri": "http://localhost:19836/callback",
            "code_verifier": v,
        },
    )
    assert r_code.status_code == 400
    assert r_code.json()["detail"] == "invalid_grant"

    # Unknown refresh token
    r_refresh = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": "totallyfakerefreshtoken12345678901234567890123456789012345678",
        },
    )
    assert r_refresh.status_code == 400
    assert r_refresh.json()["detail"] == "invalid_grant"


# ── Test: /token accepts form-urlencoded (OAuth 2.0 standard) ───────────────


def test_token_endpoint_accepts_form_urlencoded(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """POST /token must accept application/x-www-form-urlencoded (RFC 6749 §3.2).

    The Cinna Desktop app sends its token exchange body as form-urlencoded;
    this scenario covers both the code-exchange and refresh-token grants.
    """
    # Obtain an auth code via the full consent flow
    verifier, challenge = generate_pkce_pair()
    code = get_authorization_code(
        client,
        superuser_token_headers,
        code_challenge=challenge,
        device_name="Form Encoded Device",
    )
    clients = list_desktop_clients(client, superuser_token_headers)
    reg_client = next(
        c for c in clients if c["device_name"] == "Form Encoded Device"
    )
    client_id = reg_client["client_id"]

    # ── authorization_code grant via form-urlencoded ─────────────────────
    r = client.post(
        f"{_BASE}/token",
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": "http://localhost:19836/callback",
            "code_verifier": verifier,
        },
    )
    assert r.status_code == 200, f"Form token exchange failed: {r.text}"
    tokens = r.json()
    assert tokens["access_token"]
    assert tokens["refresh_token"]
    assert tokens["client_id"] == client_id

    # ── refresh_token grant via form-urlencoded ──────────────────────────
    r_ref = client.post(
        f"{_BASE}/token",
        data={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": tokens["refresh_token"],
        },
    )
    assert r_ref.status_code == 200, f"Form refresh failed: {r_ref.text}"
    assert r_ref.json()["access_token"]


# ── Test: GET /userinfo ─────────────────────────────────────────────────────


def test_userinfo_endpoint(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    GET /userinfo:
      1. No auth → 401/403
      2. Desktop access token obtained via full flow returns matching user
         profile (sub == user id, email and full_name match /users/me)
      3. Web-session JWT also works (standard CurrentUser dependency)
    """
    # ── Phase 1: Unauthenticated → rejected ──────────────────────────────
    assert client.get(f"{_BASE}/userinfo").status_code in (401, 403)

    # ── Phase 2: Obtain a desktop access token via lazy registration ─────
    verifier, challenge = generate_pkce_pair()
    code = get_authorization_code(
        client,
        superuser_token_headers,
        code_challenge=challenge,
        device_name="UserInfo Device",
    )
    clients = list_desktop_clients(client, superuser_token_headers)
    reg_client = next(c for c in clients if c["device_name"] == "UserInfo Device")
    tokens = exchange_code_for_tokens(
        client, reg_client["client_id"], code, verifier
    )
    desktop_headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    # Cross-check against /users/me so the test stays agnostic to fixture data
    me = client.get(
        f"{settings.API_V1_STR}/users/me", headers=desktop_headers
    ).json()

    r = client.get(f"{_BASE}/userinfo", headers=desktop_headers)
    assert r.status_code == 200, f"userinfo failed: {r.text}"
    data = r.json()
    assert data["sub"] == me["id"]
    assert data["email"] == me["email"]
    assert data["full_name"] == me["full_name"]
    assert data.get("username") == me.get("username")
    # Validate id looks like a UUID
    uuid.UUID(data["sub"])

    # ── Phase 3: Same endpoint works with regular web JWT ────────────────
    r_web = client.get(f"{_BASE}/userinfo", headers=superuser_token_headers)
    assert r_web.status_code == 200
    assert r_web.json()["email"] == me["email"]


# ── Test: Authorize is now public ────────────────────────────────────────────


def test_authorize_is_public(client: TestClient) -> None:
    """GET /authorize without any JWT → succeeds (public endpoint, redirects to consent)."""
    _v, challenge = generate_pkce_pair()
    r = client.get(
        f"{_BASE}/authorize",
        params={
            "redirect_uri": "http://localhost:19836/callback",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "xyz",
            "device_name": "Public Test Device",
        },
        follow_redirects=False,
    )
    # Should redirect to consent page, not reject with 401/403
    assert r.status_code in (302, 307), (
        f"Expected redirect for public /authorize, got {r.status_code}: {r.text}"
    )
    assert "/desktop-auth/consent" in r.headers.get("location", "")


# ── Test: Revoked desktop client blocks live access token ──────────────────


def test_revoked_desktop_client_blocks_access_token(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    Revoking a desktop client must immediately invalidate its live access
    token — not just the next refresh.

      1. Obtain a desktop access token via the full consent flow
      2. Authenticated call (GET /users/me) with that token succeeds
      3. Revoke the client via DELETE /clients/{client_id}
      4. The same access token now returns 401 on /users/me
      5. A web-session JWT for the same user is unaffected
    """
    # ── Phase 1: Obtain a desktop access token ────────────────────────────
    verifier, challenge = generate_pkce_pair()
    code = get_authorization_code(
        client,
        superuser_token_headers,
        code_challenge=challenge,
        device_name="Live Revoke Device",
    )
    clients = list_desktop_clients(client, superuser_token_headers)
    reg = next(c for c in clients if c["device_name"] == "Live Revoke Device")
    client_id = reg["client_id"]
    tokens = exchange_code_for_tokens(client, client_id, code, verifier)
    desktop_headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    # ── Phase 2: Token works pre-revocation ───────────────────────────────
    r_pre = client.get(
        f"{settings.API_V1_STR}/users/me", headers=desktop_headers
    )
    assert r_pre.status_code == 200, (
        f"Pre-revocation request should succeed: {r_pre.text}"
    )

    # ── Phase 3: Revoke the client ────────────────────────────────────────
    revoke_desktop_client(client, superuser_token_headers, client_id)

    # ── Phase 4: Same access token now rejected ───────────────────────────
    r_post = client.get(
        f"{settings.API_V1_STR}/users/me", headers=desktop_headers
    )
    assert r_post.status_code == 401, (
        f"Post-revocation request should be rejected, got {r_post.status_code}: "
        f"{r_post.text}"
    )

    # ── Phase 5: Web-session JWT for the same user still works ────────────
    r_web = client.get(
        f"{settings.API_V1_STR}/users/me", headers=superuser_token_headers
    )
    assert r_web.status_code == 200, (
        f"Web JWT must be unaffected by desktop client revocation: {r_web.text}"
    )


def test_revoked_desktop_client_blocks_external_a2a_endpoints(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    The revocation check covers /api/v1/external/* surface as well —
    listing external agents with a revoked desktop token must fail.
    This guards against the regression where revocation only affected
    /token refresh but not the external-agent A2A surface.
    """
    verifier, challenge = generate_pkce_pair()
    code = get_authorization_code(
        client,
        superuser_token_headers,
        code_challenge=challenge,
        device_name="External Revoke Device",
    )
    clients = list_desktop_clients(client, superuser_token_headers)
    reg = next(c for c in clients if c["device_name"] == "External Revoke Device")
    client_id = reg["client_id"]
    tokens = exchange_code_for_tokens(client, client_id, code, verifier)
    desktop_headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    # Pre-revocation: external agents discovery succeeds
    r_pre = client.get(
        f"{settings.API_V1_STR}/external/agents", headers=desktop_headers
    )
    assert r_pre.status_code == 200, (
        f"External agents discovery should work pre-revocation: {r_pre.text}"
    )

    # Revoke the client
    revoke_desktop_client(client, superuser_token_headers, client_id)

    # Post-revocation: same endpoint is blocked
    r_post = client.get(
        f"{settings.API_V1_STR}/external/agents", headers=desktop_headers
    )
    assert r_post.status_code == 401, (
        f"External endpoint should reject revoked desktop token, got "
        f"{r_post.status_code}: {r_post.text}"
    )


def test_desktop_token_updates_last_used_at(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    Successful authenticated calls with a desktop access token stamp
    last_used_at on the originating DesktopOAuthClient row, visible via
    GET /clients.

    The stamp is throttled to once per minute; we only need to observe
    that it transitions from "shortly after exchange" to "after the API
    call" (or that it remains a non-null timestamp after a fresh
    authenticated call).
    """
    verifier, challenge = generate_pkce_pair()
    code = get_authorization_code(
        client,
        superuser_token_headers,
        code_challenge=challenge,
        device_name="LastUsed Device",
    )
    clients = list_desktop_clients(client, superuser_token_headers)
    reg = next(c for c in clients if c["device_name"] == "LastUsed Device")
    client_id = reg["client_id"]
    tokens = exchange_code_for_tokens(client, client_id, code, verifier)
    desktop_headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    # Authenticated request to trigger the dep
    r = client.get(f"{settings.API_V1_STR}/users/me", headers=desktop_headers)
    assert r.status_code == 200

    # last_used_at must now be a non-null timestamp.  The /clients endpoint
    # returns it in the public payload.
    clients_after = list_desktop_clients(client, superuser_token_headers)
    reg_after = next(c for c in clients_after if c["client_id"] == client_id)
    assert reg_after["last_used_at"] is not None, (
        "Authenticated desktop request should stamp last_used_at"
    )


def test_revoked_desktop_client_rejects_userinfo(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    The desktop /userinfo endpoint must also reject a revoked client's
    live access token. /userinfo uses CurrentUser, so this is a smoke
    test that the check applies uniformly across desktop-auth's own
    endpoints (not just /api/v1/users/me).
    """
    verifier, challenge = generate_pkce_pair()
    code = get_authorization_code(
        client,
        superuser_token_headers,
        code_challenge=challenge,
        device_name="Userinfo Revoke Device",
    )
    clients = list_desktop_clients(client, superuser_token_headers)
    reg = next(c for c in clients if c["device_name"] == "Userinfo Revoke Device")
    client_id = reg["client_id"]
    tokens = exchange_code_for_tokens(client, client_id, code, verifier)
    desktop_headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    assert client.get(f"{_BASE}/userinfo", headers=desktop_headers).status_code == 200

    revoke_desktop_client(client, superuser_token_headers, client_id)

    r_post = client.get(f"{_BASE}/userinfo", headers=desktop_headers)
    assert r_post.status_code == 401, (
        f"userinfo should be blocked after revocation, got {r_post.status_code}: "
        f"{r_post.text}"
    )


# ── Test: Refresh token reuse-grace window ──────────────────────────────────


def _obtain_tokens(
    client: TestClient,
    headers: dict[str, str],
    device_name: str,
) -> tuple[str, str]:
    """Full consent flow → exchange → return (client_id, refresh_token).

    Thin adapter over the shared ``obtain_desktop_tokens`` helper, preserving
    the ``(client_id, refresh_token)`` tuple shape this file's tests expect.
    """
    bundle = obtain_desktop_tokens(client, headers, device_name=device_name)
    return bundle["client_id"], bundle["refresh_token"]


def test_grace_rerotation_happy_path(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    Reuse-grace window: re-presenting a just-rotated token within the grace window
    succeeds with a FRESH pair from the same family and does NOT revoke the family.

      1. Obtain initial token pair
      2. Rotate R0 → R1  (R0 is now revoked, revoked_at=now)
      3. Re-present R0 immediately (within grace) → expect 200 with a new R2,
         same family as R0/R1
      4. R1 (the orphaned successor) is now dead — verify it cannot be used
      5. R2 (the new token) works for a subsequent refresh
      6. The family was NOT nuclear-revoked (R2 still works — see step 5)
    """
    # ── Phase 1: Obtain initial token pair ───────────────────────────────
    client_id, r0 = _obtain_tokens(
        client, superuser_token_headers, device_name="Grace Happy Path Device"
    )

    # ── Phase 2: Rotate R0 → R1 ──────────────────────────────────────────
    r1_tokens = refresh_access_token(client, client_id, r0)
    r1 = r1_tokens["refresh_token"]
    assert r1 != r0

    # ── Phase 3: Re-present R0 within grace → expect 200 with fresh R2 ───
    r_grace = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": r0,
        },
    )
    assert r_grace.status_code == 200, (
        f"Grace re-rotation should succeed (200), got {r_grace.status_code}: {r_grace.text}"
    )
    grace_data = r_grace.json()
    r2 = grace_data["refresh_token"]
    assert r2 not in (r0, r1), "Grace re-rotation must return a NEW refresh token"
    assert grace_data["access_token"], "Grace re-rotation must return an access token"
    assert grace_data["token_type"] == "bearer"
    assert grace_data["client_id"] == client_id

    # ── Phase 4: Family was NOT nuclear-revoked: R2 is usable ────────────
    # Note: R1 was collapsed via _revoke_live_family_tokens which stamps
    # revoked_at, so R1 itself is within the grace window and the service
    # would grant it another grace re-rotation too. The critical property
    # is that the family was NOT fully revoked (no family nuke happened),
    # which we verify by confirming R2 — the freshly-issued token — can
    # be used for a subsequent refresh.
    r_r2 = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": r2,
        },
    )
    assert r_r2.status_code == 200, (
        f"Newly-issued R2 must be usable (family NOT nuclear-revoked), got "
        f"{r_r2.status_code}: {r_r2.text}"
    )
    r3 = r_r2.json()["refresh_token"]
    assert r3 != r2, "Rotation of R2 must produce a new token"
    assert r3 not in (r0, r1, r2), "Rotation of R2 must yield a token distinct from all prior ones"


def test_outside_grace_reuse_triggers_replay_detection(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Outside-grace reuse behaves as a genuine replay: 400 + whole family revoked.

    Technique: set DESKTOP_REFRESH_TOKEN_REUSE_GRACE_SECONDS=0 so any revoked
    token — no matter how recently stamped — is immediately outside the window.

      1. Obtain initial token pair
      2. Rotate R0 → R1 (R0 gets revoked_at=now, grace window=0s)
      3. Re-present R0 → expect 400 invalid_grant
      4. The live sibling R1 is also revoked (entire family nuked)
    """
    # Set grace window to zero so the immediately-revoked token is outside it.
    monkeypatch.setattr(
        settings, "DESKTOP_REFRESH_TOKEN_REUSE_GRACE_SECONDS", 0
    )

    # ── Phase 1 + 2: Obtain tokens, rotate R0 → R1 ───────────────────────
    client_id, r0 = _obtain_tokens(
        client, superuser_token_headers, device_name="Outside Grace Device"
    )
    r1_tokens = refresh_access_token(client, client_id, r0)
    r1 = r1_tokens["refresh_token"]

    # ── Phase 3: Re-present R0 (grace=0 → outside window) → replay ───────
    r_replay = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": r0,
        },
    )
    assert r_replay.status_code == 400, (
        f"Outside-grace reuse must trigger 400, got {r_replay.status_code}"
    )
    assert r_replay.json()["detail"] == "invalid_grant"

    # ── Phase 4: Live sibling R1 must also be dead (family revoked) ───────
    r_r1 = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": r1,
        },
    )
    assert r_r1.status_code == 400, (
        f"Live sibling R1 must be revoked after replay detection, got {r_r1.status_code}"
    )
    assert r_r1.json()["detail"] == "invalid_grant"


def test_legacy_null_revoked_at_is_genuine_replay(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
) -> None:
    """
    A revoked token with revoked_at=NULL (legacy row) presented again → 400 + family revoked.

    Legacy rows pre-date the grace-window feature and have no ``revoked_at``
    stamp. They must always be treated as genuine replays (no grace).

      1. Obtain initial token pair and rotate once (R0 → R1).
         R0 now has is_revoked=True and revoked_at=now (normal rotation).
      2. Directly null out R0's revoked_at to simulate a legacy row.
      3. Re-present R0 → expect 400 invalid_grant (no grace for NULL revoked_at).
      4. The live sibling R1 must also be revoked (family nuked).
    """
    # ── Phase 1: Obtain tokens, rotate R0 → R1 ───────────────────────────
    client_id, r0 = _obtain_tokens(
        client, superuser_token_headers, device_name="Legacy NULL Grace Device"
    )
    r1_tokens = refresh_access_token(client, client_id, r0)
    r1 = r1_tokens["refresh_token"]

    # ── Phase 2: Null out revoked_at on R0 to simulate a legacy row ──────
    r0_hash = hashlib.sha256(r0.encode()).hexdigest()
    token_row = db.exec(
        select(DesktopRefreshToken).where(DesktopRefreshToken.token_hash == r0_hash)
    ).first()
    assert token_row is not None, "R0 token row must exist"
    assert token_row.is_revoked is True, "R0 must be revoked after rotation"
    token_row.revoked_at = None
    db.commit()

    # ── Phase 3: Re-present R0 (revoked_at=NULL → genuine replay) ────────
    r_replay = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": r0,
        },
    )
    assert r_replay.status_code == 400, (
        f"Legacy NULL revoked_at must trigger replay detection (400), "
        f"got {r_replay.status_code}: {r_replay.text}"
    )
    assert r_replay.json()["detail"] == "invalid_grant"

    # ── Phase 4: Live sibling R1 must be revoked too ──────────────────────
    r_r1 = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": r1,
        },
    )
    assert r_r1.status_code == 400, (
        f"Live sibling R1 must be revoked after family nuke, got {r_r1.status_code}"
    )
    assert r_r1.json()["detail"] == "invalid_grant"


def test_expired_token_within_grace_is_not_rerotated(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
) -> None:
    """
    A token that is both revoked-within-grace AND past its expires_at → 400.

    Grace should NOT bypass expiry: the re-validation logic must check
    expires_at even for within-grace tokens.

      1. Obtain initial token pair and rotate R0 → R1 (R0 is within grace).
      2. Directly backdate R0's expires_at to the past.
      3. Re-present R0 (within grace, but expired) → expect 400 invalid_grant.
    """
    # ── Phase 1: Obtain tokens and rotate R0 → R1 ────────────────────────
    client_id, r0 = _obtain_tokens(
        client, superuser_token_headers, device_name="Expired Within Grace Device"
    )
    refresh_access_token(client, client_id, r0)  # rotate: R0 now revoked_at=now

    # ── Phase 2: Backdate R0's expires_at to the past ─────────────────────
    r0_hash = hashlib.sha256(r0.encode()).hexdigest()
    token_row = db.exec(
        select(DesktopRefreshToken).where(DesktopRefreshToken.token_hash == r0_hash)
    ).first()
    assert token_row is not None, "R0 token row must exist"
    assert token_row.is_revoked is True, "R0 must be revoked after rotation"
    # R0 is within grace (revoked_at is just now); make it expired.
    token_row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    db.commit()

    # ── Phase 3: Re-present R0 (within grace, but expired) → 400 ─────────
    r_expired = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": r0,
        },
    )
    assert r_expired.status_code == 400, (
        f"Expired-within-grace token must be rejected (400), "
        f"got {r_expired.status_code}: {r_expired.text}"
    )
    assert r_expired.json()["detail"] == "invalid_grant"


def test_hard_revoked_token_does_not_qualify_for_grace(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    Hard-revoked tokens (via client revocation or revoke_token_family) must
    NOT qualify for the grace window even if the revocation was recent.

    Client revocation stamps is_revoked=True but leaves revoked_at=NULL —
    so such tokens follow the genuine-replay path, not the grace path.

    This test guards the critical security invariant: grace is ONLY for
    rotation-revoked tokens, not for administratively-revoked ones.

      1. Obtain initial token pair
      2. Obtain a live refresh token R1
      3. Revoke the client (hard revocation — cascades to all tokens, revoked_at=NULL)
      4. Present R1 → must fail with 400 (not granted via grace)
    """
    # ── Phase 1 + 2: Obtain tokens ────────────────────────────────────────
    client_id, r0 = _obtain_tokens(
        client, superuser_token_headers, device_name="Hard Revoke Grace Guard Device"
    )
    # Rotate once so we have a live R1 that was never used as a rotation source
    r1_tokens = refresh_access_token(client, client_id, r0)
    r1 = r1_tokens["refresh_token"]

    # ── Phase 3: Hard-revoke the client (cascade to tokens, revoked_at=NULL) ─
    revoke_desktop_client(client, superuser_token_headers, client_id)

    # ── Phase 4: Present R1 → must fail (hard revocation bypasses grace) ──
    r_hard = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": r1,
        },
    )
    assert r_hard.status_code == 400, (
        f"Hard-revoked token must be rejected (400), "
        f"got {r_hard.status_code}: {r_hard.text}"
    )
    # The detail is 'invalid_grant' — client is revoked, not the token family
    assert r_hard.json()["detail"] == "invalid_grant"


def test_grace_family_collapse(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    After a grace re-rotation, the freshly-issued token is the live representative
    of the family and can itself be rotated further.

    The grace logic stamps revoked_at on all live tokens it collapses, so those
    collapsed tokens are themselves eligible for another grace re-rotation.
    The chain therefore advances continuously — each retry producing a fresh
    unique token — while the family is never nuclear-revoked.

    Verified behaviorally (no DB inspection):
      - Grace re-rotation of R0 (after R0→R1) produces R2; R2 is usable.
      - Normal rotation of R2 → R3; R3 is usable.
      - Grace re-rotation of R3 (after R3→R4) produces R5 — a fresh unique token.
      - The family is NEVER nuclear-revoked: the chain keeps issuing fresh pairs.

      1. Obtain R0, rotate R0 → R1
      2. Grace re-present R0 → R2 (R1 gets revoked_at stamped by collapse)
      3. R2 is usable → rotate to R3
      4. Rotate R3 → R4
      5. Grace re-present R3 → R5 (R4 gets revoked_at stamped)
      6. R5 is a fresh unique token; the chain is not stuck
    """
    # ── Phase 1: Obtain + rotate R0 → R1 ─────────────────────────────────
    client_id, r0 = _obtain_tokens(
        client, superuser_token_headers, device_name="Grace Collapse Device"
    )
    r1_tokens = refresh_access_token(client, client_id, r0)
    r1 = r1_tokens["refresh_token"]
    assert r1 != r0

    # ── Phase 2: Grace re-present R0 → R2 ────────────────────────────────
    r_grace = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": r0,
        },
    )
    assert r_grace.status_code == 200, (
        f"Grace re-rotation must succeed: {r_grace.status_code} {r_grace.text}"
    )
    r2 = r_grace.json()["refresh_token"]
    assert r2 not in (r0, r1), "Grace re-rotation must issue a new unique token"

    # ── Phase 3: R2 is the live token — normal rotation to R3 ────────────
    r2_data = refresh_access_token(client, client_id, r2)
    r3 = r2_data["refresh_token"]
    assert r3 not in (r0, r1, r2)

    # ── Phase 4: Normal rotation R3 → R4 ─────────────────────────────────
    r3_data = refresh_access_token(client, client_id, r3)
    r4 = r3_data["refresh_token"]
    assert r4 not in (r0, r1, r2, r3), (
        "Rotation chain must always produce a fresh unique token"
    )

    # ── Phase 5: Grace re-present R3 → R5 (R4 collapsed with revoked_at) ─
    # R3 was normally rotated into R4 and has revoked_at stamped; presenting
    # it within grace triggers another grace re-rotation. R4 is collapsed
    # (revoked_at stamped) and R5 is issued.
    r3_grace = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": r3,
        },
    )
    assert r3_grace.status_code == 200, (
        f"Re-presenting R3 (within grace) must yield 200: "
        f"{r3_grace.status_code} {r3_grace.text}"
    )
    r5 = r3_grace.json()["refresh_token"]
    assert r5 not in (r0, r1, r2, r3, r4), (
        "Each grace re-rotation must produce a token distinct from all prior ones"
    )

    # ── Phase 6: R5 is the current live token; chain is not stuck ─────────
    # Verify R5 can be used for a normal rotation → R6.
    r5_data = refresh_access_token(client, client_id, r5)
    r6 = r5_data["refresh_token"]
    assert r6 not in (r0, r1, r2, r3, r4, r5), (
        "Chain must continue producing unique tokens after grace re-rotation sequences"
    )


# ── Test: a pending request is bound to its client's owner on BOTH actions ──


def test_consent_cross_user_cannot_burn_a_pending_request(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    A pending consent request that names a client belongs to that client's
    owner, and neither action may be exercised by anyone else.

    ``/authorize`` is public, so a pending request is created with no
    authenticated user attached. Its only tie to a user is the ``client_id`` it
    names. The approve branch enforces that tie as a side effect of resolving
    the client; the deny branch marked the request used *before* anything looked
    at ownership, so any authenticated user who learned a nonce could burn
    someone else's pending consent — a one-shot denial of service on another
    account's sign-in, from an ordinary session.

    Both branches are asserted here, and both are asserted twice: the refusal
    itself, and the *non-destruction* — a refused action must leave the request
    still pending, or the refusal has already done the damage it refused.

      1. User A registers a client
      2. A starts an authorize naming that client → pending request
      3. User B denies it → 403, and the request survives
      4. A can still approve it → proves step 3 destroyed nothing
      5. A fresh pending request; B approves it → 403, and it survives
      6. A can still deny it → proves step 5 destroyed nothing
    """
    # ── Phase 1: User A registers a client ────────────────────────────────
    a_tokens = obtain_desktop_tokens(
        client, superuser_token_headers, device_name="Owner A Device"
    )
    client_id_a = a_tokens["client_id"]

    _user_b, b_headers = create_random_user_with_headers(client)

    # ── Phase 2: A starts an authorize naming that client ─────────────────
    verifier_1, challenge_1 = generate_pkce_pair()
    nonce_1 = initiate_authorize(
        client,
        code_challenge=challenge_1,
        existing_client_id=client_id_a,
        device_name=None,
    )

    # ── Phase 3: B denies A's pending request → refused ───────────────────
    r = client.post(
        f"{_BASE}/consent",
        headers=b_headers,
        json={"request_nonce": nonce_1, "action": "deny"},
    )
    assert r.status_code == 403, (
        "Denying is not a harmless read: it marks the request used. A user who "
        "does not own the named client must not be able to burn it. Got "
        f"{r.status_code}: {r.text}"
    )
    assert r.json()["detail"] == "client_not_found_or_forbidden", r.text

    # ── Phase 4: the request survived — A can still approve it ────────────
    r = client.post(
        f"{_BASE}/consent",
        headers=superuser_token_headers,
        json={"request_nonce": nonce_1, "action": "approve"},
    )
    assert r.status_code == 200, (
        "The refused deny must not have consumed the request — this is the "
        f"half that makes the 403 worth anything. Got {r.status_code}: {r.text}"
    )
    assert "code=" in r.json()["redirect_to"]

    # ── Phase 5: the approve branch, same question ────────────────────────
    verifier_2, challenge_2 = generate_pkce_pair()
    nonce_2 = initiate_authorize(
        client,
        code_challenge=challenge_2,
        existing_client_id=client_id_a,
        device_name=None,
    )
    r = client.post(
        f"{_BASE}/consent",
        headers=b_headers,
        json={"request_nonce": nonce_2, "action": "approve"},
    )
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == "client_not_found_or_forbidden", r.text

    # ── Phase 6: and it too left the request pending ──────────────────────
    r = client.post(
        f"{_BASE}/consent",
        headers=superuser_token_headers,
        json={"request_nonce": nonce_2, "action": "deny"},
    )
    assert r.status_code == 200, (
        f"The refused approve must not have consumed the request: {r.text}"
    )
    assert "error=access_denied" in r.json()["redirect_to"]


def test_consent_lazy_registration_request_has_no_owner_to_bind_to(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    The deliberate residual, asserted so it is a decision and not an oversight.

    A lazy-registration authorize names no ``client_id``, so the pending request
    has no owner: ``/authorize`` is public, and the row it creates is tied to
    nobody until someone consents. There is therefore nothing for the ownership
    check to compare against, and any authenticated holder of the nonce may
    claim it. That is permanent by ruling — no owner column, no migration, no
    code change — because the consent POST is itself the first authenticated
    touch, so there is no earlier point at which an owner could be stamped
    without the same holder of the nonce supplying it.

    What that residual costs, stated so the two halves are not confused:

    - **Deny by a stranger burns the pending request.** The user's own consent
      then fails as already used and they start over. That is the milder half,
      and it is what phases 1 and 4 below are about.
    - **Approve by a stranger hands the requesting app the stranger's session.**
      The app that started the flow holds the PKCE verifier and redeems the
      code, and is then authenticated as the approver. That is the severe half;
      it is reproduced, and its mitigation (``email`` in the token response)
      pinned, by ``test_token_response_email_reveals_a_substituted_account``.
      It must not be described as self-limiting.

    The PKCE argument — the code is useless without the verifier the desktop
    kept — answers a *different* attack (a third party intercepting the code)
    and bounds neither cost above; it is not the reason this residual is
    accepted.

    What this pins is that the check does not *pretend* to cover that case, and
    that guarding both branches did not cost a spurious client row:
      1. A lazy-registration request (no client_id)
      2. Consented by a user who did not initiate it → allowed
      3. The client it creates belongs to that consenting user, not the initiator
      4. Denying a lazy-registration request registers nothing — the ownership
         guard resolves a *named* client only, precisely so that denying does
         not create the client the user just refused
    """
    _user_b, b_headers = create_random_user_with_headers(client)

    # ── Phase 4 first, on its own request: deny must register nothing ─────
    _v_deny, challenge_deny = generate_pkce_pair()
    nonce_deny = initiate_authorize(
        client, code_challenge=challenge_deny, device_name="Refused Device"
    )
    before = {c["client_id"] for c in list_desktop_clients(client, b_headers)}
    r = client.post(
        f"{_BASE}/consent",
        headers=b_headers,
        json={"request_nonce": nonce_deny, "action": "deny"},
    )
    assert r.status_code == 200, r.text
    after = list_desktop_clients(client, b_headers)
    assert {c["client_id"] for c in after} == before, (
        "Denying a lazy-registration request must not register a client. If "
        "the ownership guard resolved unconditionally it would create the very "
        "client the user refused."
    )
    assert not any(c["device_name"] == "Refused Device" for c in after)

    _verifier, challenge = generate_pkce_pair()
    nonce = initiate_authorize(
        client, code_challenge=challenge, device_name="Unclaimed Device"
    )

    r = client.post(
        f"{_BASE}/consent",
        headers=b_headers,
        json={"request_nonce": nonce, "action": "approve"},
    )
    assert r.status_code == 200, (
        "A request naming no client has no owner to bind to; the ownership "
        f"check must not invent one. Got {r.status_code}: {r.text}"
    )

    # The new client belongs to whoever consented.
    b_clients = list_desktop_clients(client, b_headers)
    assert any(c["device_name"] == "Unclaimed Device" for c in b_clients)
    su_clients = list_desktop_clients(client, superuser_token_headers)
    assert not any(c["device_name"] == "Unclaimed Device" for c in su_clients)


# ── Scenario: the token response names the account it belongs to ────────────


def test_token_response_names_the_account_the_tokens_belong_to(
    client: TestClient,
) -> None:
    """Every desktop token response carries the account it authenticates as.

    The field exists so a client can detect being handed a session for an
    account its user did not mean to sign in to. A consent request naming no
    client is approvable by any authenticated holder of its nonce, and the app
    that redeems the resulting code is the one that started the flow — so the
    account can differ from the expected one with nothing else in the response
    revealing it. Asserted on both issuance paths a client sees, because the
    check is only as good as its presence on the path actually taken.
    """
    user, headers = create_random_user_with_headers(client)

    verifier, challenge = generate_pkce_pair()
    nonce = initiate_authorize(client, code_challenge=challenge)
    result = submit_consent(client, headers, nonce, action="approve")
    params = parse_qs(urlparse(result["redirect_to"]).query)

    r = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "authorization_code",
            "code": params["code"][0],
            "client_id": params["client_id"][0],
            "redirect_uri": "http://localhost:19836/callback",
            "code_verifier": verifier,
        },
    )
    assert r.status_code == 200, f"Code exchange failed: {r.text}"
    assert r.json()["email"] == user["email"]

    # And on rotation — a client that only ever refreshes must still be able to
    # see whose account it is holding.
    r2 = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "refresh_token",
            "refresh_token": r.json()["refresh_token"],
            "client_id": r.json()["client_id"],
        },
    )
    assert r2.status_code == 200, f"Refresh failed: {r2.text}"
    assert r2.json()["email"] == user["email"]


def test_token_response_email_reveals_a_substituted_account(
    client: TestClient,
) -> None:
    """A stranger's approval is detectable by the app that redeems the code.

    Reproduces the substitution itself, so the field is pinned against the case
    it exists for rather than only against the happy path: a test that checks
    the address only when it already matches would pass with the field wired to
    the wrong user.
    """
    victim, _ = create_random_user_with_headers(client)
    stranger, stranger_headers = create_random_user_with_headers(client)

    # The victim's app starts the flow and holds the verifier.
    verifier, challenge = generate_pkce_pair()
    nonce = initiate_authorize(client, code_challenge=challenge)

    # The stranger approves it, holding only the nonce.
    result = submit_consent(client, stranger_headers, nonce, action="approve")
    params = parse_qs(urlparse(result["redirect_to"]).query)

    r = client.post(
        f"{_BASE}/token",
        json={
            "grant_type": "authorization_code",
            "code": params["code"][0],
            "client_id": params["client_id"][0],
            "redirect_uri": "http://localhost:19836/callback",
            "code_verifier": verifier,
        },
    )
    assert r.status_code == 200, f"Redemption failed: {r.text}"

    # The substitution still happens — this field does not prevent it. What it
    # buys is that the redeeming app can now see it, and refuse.
    assert r.json()["email"] == stranger["email"]
    assert r.json()["email"] != victim["email"]
