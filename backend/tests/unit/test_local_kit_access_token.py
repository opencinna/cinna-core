"""Kit ``cinna_credentials.access_token`` and ``cinna-plugin.schema.json``.

Pure unit tests (no DB, no network): the reader's token opener is replaced by a
fake, and the schema is checked with ``jsonschema`` when it is installed.
Script lookup mirrors ``test_local_kit_credentials_reader.py``.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import time
import urllib.error
from pathlib import Path

import pytest


def _find_kit_file(rel: Path) -> Path | None:
    override = os.environ.get("LOCAL_AGENT_KIT_DIR")
    if override:
        candidate = Path(override) / rel
        return candidate if candidate.is_file() else None
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "docs" / "local_agent_kit" / rel
        if candidate.is_file():
            return candidate
    return None


SCRIPT = _find_kit_file(Path("templates/agent/scripts/cinna_credentials.py"))
SCHEMA = _find_kit_file(Path("schema/cinna-plugin.schema.json"))

TOKEN_URL = "http://127.0.0.1:9/tokens"
BEARER = "bearer-secret"
CRED_ID = "0b6f3c1e-1111-2222-3333-444455556666"


class FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload).encode()

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False


class FakeOpener:
    """Stands in for the reader's ``urlopen``; records every request."""

    def __init__(self, outcome) -> None:
        self.outcome = outcome
        self.requests: list = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return FakeResponse(self.outcome)


def _http_error(code: int, body: dict | None = None) -> urllib.error.HTTPError:
    raw = json.dumps(body or {}).encode()
    return urllib.error.HTTPError(TOKEN_URL, code, "err", {}, io.BytesIO(raw))


@pytest.fixture
def reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    if SCRIPT is None:
        pytest.skip("cinna_credentials.py not found in any kit copy")
    spec = importlib.util.spec_from_file_location("cinna_credentials_token_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    (tmp_path / "credentials").mkdir()
    monkeypatch.setattr(module, "AGENT_ROOT", tmp_path)
    monkeypatch.setattr(module, "CLOUD_CREDENTIALS", tmp_path / "credentials" / "credentials.json")
    monkeypatch.setattr(module, "LOCAL_ENV", tmp_path / "credentials" / ".env")
    monkeypatch.setattr(module, "MANIFEST", tmp_path / "cinna-agent.json")
    for var in list(os.environ):
        if var.startswith(("CINNA_SLOTS_", "CINNA_CREDENTIALS_")):
            monkeypatch.delenv(var)
    monkeypatch.setenv("CINNA_CREDENTIALS_TOKEN_URL", TOKEN_URL)
    monkeypatch.setenv("CINNA_CREDENTIALS_TOKEN", BEARER)
    monkeypatch.setattr(module.time, "sleep", lambda _s: None)
    module._broker_cache.clear()
    return module


def _deliver(reader, *, token: str = "delivered", expires_in: float | None = -10) -> None:
    data: dict = {"access_token": token}
    if expires_in is not None:
        data["expires_at"] = int(time.time() + expires_in)
    entry = {"id": CRED_ID, "name": "Odoo", "type": "oauth2_app",
             "service_uri": "https://do.example.com", "credential_data": data}
    reader.CLOUD_CREDENTIALS.write_text(json.dumps([entry]))


def _use(reader, monkeypatch, outcome) -> FakeOpener:
    opener = FakeOpener(outcome)
    monkeypatch.setattr(reader, "_BROKER_OPENER", opener)
    return opener


def test_access_token_fetches_fresh_token_when_delivered_one_is_expired(reader, monkeypatch) -> None:
    _deliver(reader, expires_in=-10)
    known = json.loads(reader.CLOUD_CREDENTIALS.read_text())[0]["credential_data"]["expires_at"]
    opener = _use(reader, monkeypatch, {"access_token": "fresh"})

    assert reader.access_token(CRED_ID) == "fresh"

    (request,) = opener.requests
    assert request.get_method() == "POST"
    assert request.full_url == f"{TOKEN_URL}/{CRED_ID}/access-token"
    assert request.get_header("Authorization") == f"Bearer {BEARER}"
    assert json.loads(request.data) == {"min_ttl": 300, "known_expires_at": known}


def test_access_token_uses_delivered_token_without_network_when_long_lived(reader, monkeypatch) -> None:
    _deliver(reader, expires_in=3600)
    opener = _use(reader, monkeypatch, {"access_token": "fresh"})

    assert reader.access_token(CRED_ID) == "delivered"
    assert opener.requests == []


def test_access_token_refetches_when_remaining_is_below_min_ttl(reader, monkeypatch) -> None:
    _deliver(reader, expires_in=100)
    opener = _use(reader, monkeypatch, {"access_token": "fresh"})

    assert reader.access_token(CRED_ID, min_ttl=600) == "fresh"
    assert json.loads(opener.requests[0].data)["min_ttl"] == 600


@pytest.mark.parametrize(("asked", "sent"), [(99999, 1800), (-5, 0)])
def test_access_token_clamps_min_ttl(reader, monkeypatch, asked: int, sent: int) -> None:
    _deliver(reader, expires_in=-10)
    opener = _use(reader, monkeypatch, {"access_token": "fresh"})

    reader.access_token(CRED_ID, min_ttl=asked)
    assert json.loads(opener.requests[0].data)["min_ttl"] == sent


def test_access_token_unreachable_returns_delivered_token_while_unexpired(reader, monkeypatch) -> None:
    _deliver(reader, expires_in=100)
    _use(reader, monkeypatch, urllib.error.URLError("connection refused"))

    assert reader.access_token(CRED_ID, min_ttl=600) == "delivered"


def test_access_token_unreachable_and_expired_raises_unavailable(reader, monkeypatch) -> None:
    _deliver(reader, expires_in=-10)
    _use(reader, monkeypatch, urllib.error.URLError("connection refused"))

    with pytest.raises(reader.CredentialRefreshError) as exc:
        reader.access_token(CRED_ID)
    assert exc.value.code == "unavailable"


def test_access_token_without_token_endpoint_env_uses_unexpired_delivered_token(reader, monkeypatch) -> None:
    monkeypatch.delenv("CINNA_CREDENTIALS_TOKEN_URL")
    monkeypatch.delenv("CINNA_CREDENTIALS_TOKEN")
    _deliver(reader, expires_in=100)

    assert reader.access_token(CRED_ID, min_ttl=600) == "delivered"


def test_access_token_refusal_detail_code_becomes_refresh_error(reader, monkeypatch) -> None:
    _deliver(reader, expires_in=-10)
    _use(reader, monkeypatch, _http_error(400, {"detail": {"code": "reauthorization_required"}}))

    with pytest.raises(reader.CredentialRefreshError) as exc:
        reader.access_token(CRED_ID)
    assert exc.value.code == "reauthorization_required"
    assert exc.value.credential_id == CRED_ID
    assert "reauthorization_required" in str(exc.value)


def test_access_token_423_raises_credential_locked(reader, monkeypatch) -> None:
    _deliver(reader, expires_in=-10)
    _use(reader, monkeypatch, _http_error(423))

    with pytest.raises(reader.CredentialLocked):
        reader.access_token(CRED_ID)


def test_access_token_unknown_credential_raises_not_linked(reader, monkeypatch) -> None:
    reader.CLOUD_CREDENTIALS.write_text("[]")
    _use(reader, monkeypatch, {"access_token": "fresh"})

    with pytest.raises(reader.CredentialRefreshError) as exc:
        reader.access_token("nope")
    assert exc.value.code == "credential_not_linked"


@pytest.mark.parametrize(
    "new_url,new_bearer,old_set,url,bearer",
    [
        ("http://127.0.0.1:9/new", "new-bearer", False, "http://127.0.0.1:9/new", "new-bearer"),
        ("http://127.0.0.1:9/new", "new-bearer", True, "http://127.0.0.1:9/new", "new-bearer"),
        (None, None, True, TOKEN_URL, BEARER),
        ("", "", True, TOKEN_URL, BEARER),
        ("   ", "   ", True, TOKEN_URL, BEARER),
    ],
)
def test_access_token_endpoint_variable_names(
    reader, monkeypatch, new_url, new_bearer, old_set, url, bearer
) -> None:
    if not old_set:
        monkeypatch.delenv("CINNA_CREDENTIALS_TOKEN_URL")
        monkeypatch.delenv("CINNA_CREDENTIALS_TOKEN")
    for var, value in (("CINNA_SLOTS_REFRESH_URL", new_url), ("CINNA_SLOTS_BEARER", new_bearer)):
        if value is not None:
            monkeypatch.setenv(var, value)
    _deliver(reader, expires_in=-10)
    opener = _use(reader, monkeypatch, {"access_token": "fresh"})

    assert reader.access_token(CRED_ID) == "fresh"

    (request,) = opener.requests
    assert request.full_url == f"{url}/{CRED_ID}/access-token"
    assert request.get_header("Authorization") == f"Bearer {bearer}"


# -- cinna-plugin.schema.json ---------------------------------------------------

# The example of guides/08-knowledge-and-local-skills.md (contract 1.35.0).
PLUGIN_EXAMPLE = {
    "schema": 1,
    "credentials": [
        {
            "slot": "https://do.example.com",
            "type": "oauth2_app",
            "description": "Your company Odoo account. Sign in with Odoo; the agent acts as you.",
        }
    ],
}


@pytest.fixture
def validator():
    jsonschema = pytest.importorskip("jsonschema")
    if SCHEMA is None:
        pytest.skip("cinna-plugin.schema.json not found")
    schema = json.loads(SCHEMA.read_text())
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema)


def _errors(validator, doc) -> list:
    return list(validator.iter_errors(doc))


def test_plugin_schema_accepts_documented_example(validator) -> None:
    assert _errors(validator, PLUGIN_EXAMPLE) == []


def test_plugin_schema_accepts_schema_only_and_unknown_keys(validator) -> None:
    doc = {"schema": 1, "future": {"a": 1},
           "credentials": [{"slot": "https://a.example", "type": "api_token", "extra": True}]}
    assert _errors(validator, doc) == []


@pytest.mark.parametrize(
    "doc",
    [
        {"credentials": []},
        {"schema": 2},
        {"schema": "1"},
        {"schema": 1, "credentials": [{"type": "api_token"}]},
        {"schema": 1, "credentials": [{"slot": "https://a.example"}]},
        {"schema": 1, "credentials": [{"slot": "https://a.example", "type": "made_up"}]},
        {"schema": 1, "credentials": [{"slot": "has space", "type": "api_token"}]},
        {"schema": 1, "credentials": [{"slot": "https://a.example", "type": "api_token",
                                       "description": "x" * 1025}]},
        {"schema": 1, "credentials": [
            {"slot": f"https://a{i}.example", "type": "api_token"} for i in range(21)]},
        ["not", "an", "object"],
    ],
    ids=["missing_schema", "schema_2", "schema_string", "missing_slot", "missing_type",
         "unknown_type", "bad_slot_pattern", "description_too_long", "over_20_entries",
         "not_an_object"],
)
def test_plugin_schema_rejects_invalid_files(validator, doc) -> None:
    assert _errors(validator, doc) != []


def test_plugin_schema_accepts_exactly_20_entries(validator) -> None:
    doc = {"schema": 1, "credentials": [
        {"slot": f"https://a{i}.example", "type": "api_token"} for i in range(20)]}
    assert _errors(validator, doc) == []
