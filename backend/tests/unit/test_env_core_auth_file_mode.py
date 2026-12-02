"""Unit tests: env-core inbound auth and token consumers in file mode.

Plan: docs/plans/agent_container_keep_on_start_plan.md §10 P1.
"""
import asyncio
import hashlib
import hmac as hmac_mod
import json

import pytest
from fastapi import HTTPException

from core import agent_token as at
from core.server.active_session_manager import ActiveSessionManager
from core.server.routes import verify_auth_token
from core.server.tools.cinna_tasks_protocol import CinnaTasksClient


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv(at.TOKEN_FILE_ENV, raising=False)
    monkeypatch.delenv(at.TOKEN_ENV, raising=False)
    monkeypatch.setattr(at, "_last_logged_failure", None)


@pytest.fixture
def token_file(tmp_path, monkeypatch):
    path = tmp_path / "agent_token"
    path.write_text("tok-1\n")
    monkeypatch.setenv(at.TOKEN_FILE_ENV, str(path))
    return path


def _verify(header):
    return asyncio.run(verify_auth_token(header))


def _sign(context: dict, key: str) -> str:
    canonical = json.dumps(context, sort_keys=True, separators=(",", ":")).encode()
    return hmac_mod.new(key.encode(), canonical, hashlib.sha256).hexdigest()


# --- verify_auth_token ------------------------------------------------------

def test_verify_accepts_file_token(token_file):
    assert _verify("Bearer tok-1") is None


def test_verify_rejects_previous_token_after_rotation(token_file):
    assert _verify("Bearer tok-1") is None
    token_file.write_text("tok-2")
    with pytest.raises(HTTPException) as ei:
        _verify("Bearer tok-1")
    assert ei.value.status_code == 401
    assert _verify("Bearer tok-2") is None


def test_verify_rejects_missing_header_in_file_mode(token_file):
    with pytest.raises(HTTPException) as ei:
        _verify(None)
    assert ei.value.status_code == 401


def test_verify_503_when_file_missing_in_file_mode(token_file):
    token_file.unlink()
    with pytest.raises(HTTPException) as ei:
        _verify("Bearer tok-1")
    assert ei.value.status_code == 503
    assert ei.value.detail == "agent_token_unavailable"


def test_verify_503_when_file_empty_in_file_mode(token_file):
    token_file.write_text("")
    with pytest.raises(HTTPException) as ei:
        _verify(None)
    assert ei.value.status_code == 503


def test_verify_allows_all_only_in_legacy_no_token_mode():
    assert _verify(None) is None
    assert _verify("Bearer anything") is None


def test_verify_env_only_mode_still_enforced(monkeypatch):
    monkeypatch.setenv(at.TOKEN_ENV, "env-tok")
    assert _verify("Bearer env-tok") is None
    with pytest.raises(HTTPException) as ei:
        _verify("Bearer nope")
    assert ei.value.status_code == 401


# --- _verify_hmac -----------------------------------------------------------

CTX = {"session": "s1", "user": "u1"}


def test_hmac_false_in_file_mode_with_missing_file(token_file):
    sig = _sign(CTX, "tok-1")
    token_file.unlink()
    assert ActiveSessionManager._verify_hmac(CTX, sig) is False


def test_hmac_true_in_legacy_mode_without_token():
    assert ActiveSessionManager._verify_hmac(CTX, "whatever") is True


def test_hmac_matches_key_after_rotation(token_file):
    old_sig = _sign(CTX, "tok-1")
    assert ActiveSessionManager._verify_hmac(CTX, old_sig) is True
    token_file.write_text("tok-2")
    assert ActiveSessionManager._verify_hmac(CTX, old_sig) is False
    assert ActiveSessionManager._verify_hmac(CTX, _sign(CTX, "tok-2")) is True


# --- protocol client --------------------------------------------------------

def test_tasks_client_resolves_rotated_token_per_request(token_file):
    client = CinnaTasksClient(backend_url="http://b", env_id="e")
    assert client._headers()["Authorization"] == "Bearer tok-1"
    token_file.write_text("tok-2")
    assert client._headers()["Authorization"] == "Bearer tok-2"


def test_tasks_client_explicit_value_or_assignment_pins_token(token_file):
    pinned = CinnaTasksClient(backend_url="http://b", auth_token="pinned", env_id="e")
    token_file.write_text("tok-2")
    assert pinned.auth_token == "pinned"
    client = CinnaTasksClient(backend_url="http://b", env_id="e")
    client.auth_token = "assigned"
    assert client._headers()["Authorization"] == "Bearer assigned"
