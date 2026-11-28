"""Kit credential reader (``templates/agent/scripts/cinna_credentials.py``).

Covers the reader-side half of Desktop credential delivery
(docs/application/desktop_credentials/README.md): a type/service_uri lookup
that matches several declared slots refuses to guess, and an attached entry the
host could not deliver (``unavailable_reason``) blocks the env fallback and is
named in ``require_*`` errors and in ``main()``'s report.

The script is located like ``test_local_kit_tool.py`` locates the kit: repo
``docs/local_agent_kit/`` first, then the synced snapshot under
``app/env-templates/.../knowledge/local-kit/`` (the only copy mounted in the
backend container). ``KIT_SOURCE`` names
which copy ran. The API side of the same contract lives in
``tests/api/external/test_desktop_credentials.py``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import stat
import types
from pathlib import Path

import pytest


def _find_script() -> Path | None:
    rel = Path("templates") / "agent" / "scripts" / "cinna_credentials.py"
    override = os.environ.get("LOCAL_AGENT_KIT_DIR")
    if override:
        candidate = Path(override) / rel
        return candidate if candidate.is_file() else None
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "docs" / "local_agent_kit" / rel
        if candidate.is_file():
            return candidate
    snapshot = (
        here.parents[2]
        / "app"
        / "env-templates"
        / "platform-knowledge-env"
        / "app"
        / "workspace"
        / "knowledge"
        / "local-kit"
        / rel
    )
    return snapshot if snapshot.is_file() else None


SCRIPT = _find_script()
if SCRIPT is None:
    pytest.skip("cinna_credentials.py not found in any kit copy", allow_module_level=True)
KIT_SOURCE = "docs" if "local_agent_kit" in SCRIPT.parts else "snapshot"


@pytest.fixture
def reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Load a fresh copy of the reader rooted at a temporary agent folder."""
    spec = importlib.util.spec_from_file_location("cinna_credentials_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    (tmp_path / "credentials").mkdir()
    monkeypatch.setattr(module, "AGENT_ROOT", tmp_path)
    monkeypatch.setattr(module, "CLOUD_CREDENTIALS", tmp_path / "credentials" / "credentials.json")
    monkeypatch.setattr(module, "LOCAL_ENV", tmp_path / "credentials" / ".env")
    monkeypatch.setattr(module, "MANIFEST", tmp_path / "cinna-agent.json")
    for var in ("CINNA_CREDENTIALS_PATH", "CINNA_CREDENTIALS_URL",
                "CINNA_CREDENTIALS_TOKEN", "CINNA_CREDENTIALS_SCRATCH"):
        monkeypatch.delenv(var, raising=False)
    module._broker_cache.clear()
    for key in list(os.environ):
        if key.startswith(("GMAIL_", "ERP_", "CRM_", "API_TOKEN_", "VENDOR_")):
            monkeypatch.delenv(key)
    return module


def _write(reader, slots: list[dict], entries: list[dict]) -> None:
    reader.MANIFEST.write_text(json.dumps({"credentials": slots}))
    reader.CLOUD_CREDENTIALS.write_text(json.dumps(entries))


def test_script_source_is_resolved() -> None:
    assert SCRIPT.is_file()
    assert KIT_SOURCE in ("docs", "snapshot")


def test_ambiguous_type_lookup_raises_instead_of_guessing(reader) -> None:
    _write(
        reader,
        [
            {"name": "ERP", "type": "api_token", "service_uri": "erp"},
            {"name": "CRM", "type": "api_token", "service_uri": "crm"},
        ],
        [
            {"name": "ERP", "type": "api_token", "service_uri": "erp",
             "credential_data": {"http_header_value": "Bearer erp"}},
            {"name": "CRM", "type": "api_token", "service_uri": "crm",
             "credential_data": {"http_header_value": "Bearer crm"}},
        ],
    )
    with pytest.raises(reader.CredentialError) as exc:
        reader.require_credential("api_token")
    message = str(exc.value)
    assert "several declared slots" in message
    assert "'ERP'" in message and "'CRM'" in message
    # Slot names and unambiguous service_uris still resolve.
    assert reader.require_credential("CRM", "http_header_value") == "Bearer crm"
    assert reader.require_credential("erp", "http_header_value") == "Bearer erp"


def test_unique_type_lookup_still_resolves(reader) -> None:
    _write(
        reader,
        [{"name": "ERP", "type": "api_token", "service_uri": "erp"}],
        [{"name": "ERP", "type": "api_token", "service_uri": "erp",
          "credential_data": {"http_header_value": "Bearer erp"}}],
    )
    assert reader.require_credential("api_token", "http_header_value") == "Bearer erp"


def test_unavailable_reason_blocks_env_fallback_and_is_reported(
    reader, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(
        reader,
        [
            {"name": "Mailbox", "type": "email_imap", "service_uri": "mailbox",
             "env_prefix": "MAILBOX_"},
            {"name": "ERP", "type": "api_token", "service_uri": "erp"},
            {"name": "CRM", "type": "odoo", "service_uri": "crm"},
        ],
        [
            {"name": "Mailbox", "type": "email_imap", "service_uri": "mailbox",
             "credential_data": {}, "unavailable_reason": "local_use_not_allowed"},
            {"name": "ERP", "type": "api_token", "service_uri": "erp",
             "credential_data": {"http_header_value": "Bearer erp"}},
        ],
    )
    # A local .env value must not paper over an attached-but-undelivered entry.
    monkeypatch.setenv("MAILBOX_PASSWORD", "stale-local-token")

    assert reader.unavailable_reason("Mailbox") == (
        "its owner has not allowed use on this computer (local_use_not_allowed)"
    )
    assert reader.has_credential("Mailbox") is False
    with pytest.raises(reader.CredentialError) as exc:
        reader.require_credential("Mailbox")
    assert "is unavailable" in str(exc.value)
    assert "local_use_not_allowed" in str(exc.value)
    assert "stale-local-token" not in str(exc.value)

    with pytest.raises(reader.CredentialError) as exc:
        reader.require_slot("mailbox")
    assert "unavailable" in str(exc.value)
    assert "local_use_not_allowed" in str(exc.value)

    # A slot with no entry at all keeps the "not configured" wording.
    with pytest.raises(reader.CredentialError) as exc:
        reader.require_credential("CRM")
    assert "not configured" in str(exc.value)

    assert reader.main() == 0
    out = capsys.readouterr().out.splitlines()
    assert out == [
        "Mailbox: unavailable: its owner has not allowed use on this computer "
        "(local_use_not_allowed)",
        "ERP: configured",
        "CRM: missing",
    ]
    assert not any("Bearer" in line or "stale-local" in line for line in out)


def test_unknown_unavailable_reason_uses_generic_hint(reader) -> None:
    _write(
        reader,
        [{"name": "ERP", "type": "api_token", "service_uri": "erp"}],
        [{"name": "ERP", "type": "api_token", "service_uri": "erp",
          "credential_data": {}, "unavailable_reason": "something_new"}],
    )
    with pytest.raises(reader.CredentialError) as exc:
        reader.require_slot("erp")
    assert "it could not be delivered (something_new)" in str(exc.value)


@pytest.mark.parametrize(
    "reason,hint",
    [
        ("pending_authorization", "the Google account has not been connected yet"),
        ("reauthorization_required", "Google needs the account reconnected"),
        ("token_unavailable", "Google did not issue a token just now; try again"),
    ],
)
def test_google_oauth_refusal_reasons_have_hints(
    reader, monkeypatch: pytest.MonkeyPatch, reason: str, hint: str
) -> None:
    # Contract 1.14.0: OAuth slots are deliverable on desktop; core refuses with
    # one of three reasons when it cannot hand out a token right now.
    _write(
        reader,
        [{"name": "Gmail", "type": "gmail_oauth", "service_uri": "gmail",
          "env_prefix": "GMAIL_"}],
        [{"name": "Gmail", "type": "gmail_oauth", "service_uri": "gmail",
          "credential_data": {}, "unavailable_reason": reason}],
    )
    monkeypatch.setenv("GMAIL_ACCESS_TOKEN", "stale-local-token")

    assert reader.unavailable_reason("Gmail") == f"{hint} ({reason})"
    assert reader.has_credential("Gmail") is False
    with pytest.raises(reader.CredentialError) as exc:
        reader.require_slot("gmail")
    assert f"{hint} ({reason})" in str(exc.value)
    assert "stale-local-token" not in str(exc.value)


# ---------------------------------------------------------------------------
# Kit contract 1.7.0: issued agent_api keys + agent_api_session
# ---------------------------------------------------------------------------

import http.server
import threading
from contextlib import contextmanager


def test_helper_version_is_1_29_1_and_not_ahead_of_the_contract(reader) -> None:
    # HELPER_VERSION names the contract the helper last changed in; later
    # contracts that leave the helper alone do not move it.
    assert reader.HELPER_VERSION == "1.29.1"
    if KIT_SOURCE == "docs":
        contract = (SCRIPT.parents[3] / "CONTRACT_VERSION").read_text().strip()
        as_tuple = lambda v: tuple(int(p) for p in v.split("."))  # noqa: E731
        assert as_tuple(contract)[0] == as_tuple(reader.HELPER_VERSION)[0]
        assert as_tuple(contract) >= as_tuple(reader.HELPER_VERSION)


@pytest.mark.parametrize(
    "reason,key_status,hint",
    [
        ("key_revoked", "revoked_by_issuer", "revoked"),
        ("key_revoked", "producer_removed", "revoked"),
        ("key_expired", "expired", "expired"),
        ("key_paused", "external_access_paused", "paused"),
        ("key_paused", "api_disabled", "paused"),
    ],
)
def test_unavailable_issued_key_raises_with_reason_and_key_status(
    reader, reason: str, key_status: str, hint: str
) -> None:
    _write(
        reader,
        [{"name": "CRM API", "type": "agent_api", "service_uri": "crm-api"}],
        [{"name": "CRM API", "type": "agent_api", "service_uri": "crm-api",
          "unavailable_reason": reason, "key_status": key_status,
          "credential_data": {"base_url": "https://x/api", "spec_url": "https://x/s",
                              "label": "k", "producer_agent_id": "p"}}],
    )
    expected_hints = {"revoked": "revoked", "expired": "expired", "paused": "paused"}
    for call in (
        lambda: reader.agent_api_session("crm-api"),
        lambda: reader.agent_api_session("CRM API"),
        lambda: reader.require_slot("crm-api"),
    ):
        with pytest.raises(reader.CredentialError) as exc:
            call()
        message = str(exc.value)
        assert "unavailable" in message
        assert reason in message and key_status in message
        assert expected_hints[hint] in message
    assert reader.has_credential("CRM API") is False


def test_agent_api_session_rejects_other_types_and_unconfigured_slots(reader) -> None:
    _write(
        reader,
        [{"name": "ERP", "type": "api_token", "service_uri": "erp"},
         {"name": "CRM API", "type": "agent_api", "service_uri": "crm-api"}],
        [{"name": "ERP", "type": "api_token", "service_uri": "erp",
          "credential_data": {"http_header_value": "Bearer x", "token": "t", "base_url": "u"}}],
    )
    with pytest.raises(reader.CredentialError) as exc:
        reader.agent_api_session("erp")
    assert "not 'agent_api'" in str(exc.value)
    with pytest.raises(reader.CredentialError) as exc:
        reader.agent_api_session("crm-api")
    assert "not configured" in str(exc.value)


class _Recorder(http.server.BaseHTTPRequestHandler):
    """Records (path, Authorization) and serves a few redirect shapes."""

    seen: list[tuple[str, str | None]]
    cross_target: str = ""
    same_target: str = ""

    def log_message(self, *args) -> None:  # silence
        pass

    def _handle(self) -> None:
        type(self).seen.append((self.path, self.headers.get("Authorization")))
        if self.path.endswith("/redir-same"):
            self.send_response(302)
            self.send_header("Location", type(self).same_target)
            self.end_headers()
            return
        if self.path.endswith("/redir-cross"):
            self.send_response(302)
            self.send_header("Location", type(self).cross_target)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length") or 0)
        echoed = self.rfile.read(length).decode() if length else ""
        body = json.dumps({"path": self.path, "method": self.command, "body": echoed}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _handle


@contextmanager
def _server():
    handler = type("H", (_Recorder,), {"seen": []})
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd, handler
    finally:
        httpd.shutdown()
        httpd.server_close()


def _key_entry(base_url: str, token: str) -> dict:
    return {"name": "CRM API", "type": "agent_api", "service_uri": "crm-api",
            "credential_data": {"base_url": base_url, "token": token,
                                "spec_url": f"{base_url}/openapi.json",
                                "label": "k", "producer_agent_id": "p"}}


def test_agent_api_session_joins_paths_attaches_bearer_and_rereads_token(reader) -> None:
    with _server() as (httpd, handler):
        base = f"http://127.0.0.1:{httpd.server_port}/api/v1/agent-api/p"
        slots = [{"name": "CRM API", "type": "agent_api", "service_uri": "crm-api"}]
        _write(reader, slots, [_key_entry(base, "tok-1")])

        session = reader.agent_api_session("crm-api")
        assert session.base_url == base
        assert session.spec_url == f"{base}/openapi.json"

        assert session.get_json("orders", params={"q": "a b"}) == {
            "path": "/api/v1/agent-api/p/orders?q=a+b", "method": "GET", "body": "",
        }
        assert session.get("/leading/slash").ok
        out = session.post_json("orders", {"n": 1})
        assert out["method"] == "POST" and json.loads(out["body"]) == {"n": 1}
        assert [p for p, _ in handler.seen][:2] == [
            "/api/v1/agent-api/p/orders?q=a+b", "/api/v1/agent-api/p/leading/slash",
        ]
        assert {a for _, a in handler.seen} == {"Bearer tok-1"}

        # Rotation: a new token in the file is used by the SAME session object.
        reader.CLOUD_CREDENTIALS.write_text(json.dumps([_key_entry(base, "tok-2")]))
        session.get("ping")
        assert handler.seen[-1][1] == "Bearer tok-2"

        # A caller-supplied Authorization header never overrides the key.
        session.get("ping", headers={"Authorization": "Bearer evil"})
        assert handler.seen[-1][1] == "Bearer tok-2"


def test_agent_api_session_strips_authorization_on_cross_origin_redirect_keeps_same_origin(
    reader,
) -> None:
    with _server() as (a, a_h), _server() as (b, b_h):
        base = f"http://127.0.0.1:{a.server_port}/api/v1/agent-api/p"
        a_h.same_target = f"{base}/landed"
        a_h.cross_target = f"http://127.0.0.1:{b.server_port}/landing"
        _write(
            reader,
            [{"name": "CRM API", "type": "agent_api", "service_uri": "crm-api"}],
            [_key_entry(base, "tok-1")],
        )
        session = reader.agent_api_session("crm-api")

        same = session.get("redir-same")
        assert same.ok and same.json()["path"].endswith("/landed")
        assert [auth for path, auth in a_h.seen if path.endswith("/landed")] == ["Bearer tok-1"]

        cross = session.get("redir-cross")
        assert cross.ok
        assert b_h.seen == [("/landing", None)], "Authorization must not cross origins"
        # The first hop (same origin as base_url) did carry it.
        assert [auth for path, auth in a_h.seen if path.endswith("/redir-cross")] == ["Bearer tok-1"]

        # An absolute URL on another origin never receives the key either.
        session.get(f"http://127.0.0.1:{b.server_port}/direct")
        assert b_h.seen[-1] == ("/direct", None)


def test_agent_api_session_requests_mode(reader) -> None:
    requests = pytest.importorskip("requests")
    with _server() as (a, a_h), _server() as (b, b_h):
        base = f"http://127.0.0.1:{a.server_port}/api/v1/agent-api/p"
        a_h.cross_target = f"http://127.0.0.1:{b.server_port}/landing"
        _write(
            reader,
            [{"name": "CRM API", "type": "agent_api", "service_uri": "crm-api"}],
            [_key_entry(base, "tok-1")],
        )
        session = reader.agent_api_session("crm-api", requests=True)
        assert isinstance(session, requests.Session)
        assert session.base_url == base
        assert session.get("orders").status_code == 200
        assert a_h.seen[-1] == ("/api/v1/agent-api/p/orders", "Bearer tok-1")
        assert session.get("redir-cross").status_code == 200
        assert b_h.seen[-1] == ("/landing", None)


def test_agent_api_session_refuses_when_base_url_origin_changes_after_construction(
    reader,
) -> None:
    """The entry's base_url is re-read per request; a different origin than the
    one fixed at construction raises CredentialError and sends nothing."""
    with _server() as (a, a_h), _server() as (b, b_h):
        base = f"http://127.0.0.1:{a.server_port}/api/v1/agent-api/p"
        slots = [{"name": "CRM API", "type": "agent_api", "service_uri": "crm-api"}]
        _write(reader, slots, [_key_entry(base, "tok-1")])
        session = reader.agent_api_session("crm-api")
        assert session.get("ping").ok
        sent_before = len(a_h.seen)

        moved = f"http://127.0.0.1:{b.server_port}/api/v1/agent-api/p"
        reader.CLOUD_CREDENTIALS.write_text(json.dumps([_key_entry(moved, "tok-1")]))
        with pytest.raises(reader.CredentialError):
            session.get("ping")
        assert len(a_h.seen) == sent_before
        assert b_h.seen == []

        # A same-origin path change (e.g. a different producer id) is allowed.
        same_origin = f"http://127.0.0.1:{a.server_port}/api/v1/agent-api/other"
        reader.CLOUD_CREDENTIALS.write_text(json.dumps([_key_entry(same_origin, "tok-1")]))
        assert session.get("ping").ok


# ---------------------------------------------------------------------------
# Kit contract 1.23.0: an api_token slot is one header pair in both runtimes
# ---------------------------------------------------------------------------

_VENDOR_SLOT = {"name": "vendor-api", "type": "api_token", "env_prefix": "VENDOR_",
                "fields": ["api_token"]}


def _env(reader, text: str) -> None:
    reader.MANIFEST.write_text(json.dumps({"credentials": [_VENDOR_SLOT]}))
    reader.LOCAL_ENV.write_text(text)


def test_env_api_token_alone_is_a_bearer_header(reader) -> None:
    _env(reader, "VENDOR_API_TOKEN=tok-1\n")
    cfg = reader.require_credential("vendor-api")
    assert cfg["http_header_name"] == "Authorization"
    assert cfg["http_header_value"] == "Bearer tok-1"
    assert cfg["api_token"] == "tok-1"  # raw key kept locally
    assert reader.api_token_headers("vendor-api") == {"Authorization": "Bearer tok-1"}
    # A lookup by type resolves the same derived pair.
    assert reader.require_credential("api_token", "http_header_value") == "Bearer tok-1"


def test_env_empty_type_and_template_are_not_missing(reader) -> None:
    # The variables exist but are empty: still a configured bearer slot.
    _env(reader, "VENDOR_API_TOKEN=tok-1\nVENDOR_API_TOKEN_TYPE=\nVENDOR_API_TOKEN_TEMPLATE=\n")
    assert reader.has_credential("vendor-api") is True
    assert reader.api_token_headers("vendor-api") == {"Authorization": "Bearer tok-1"}


@pytest.mark.parametrize(
    "template,expected",
    [
        ("X-API-Key: {TOKEN}", {"X-API-Key": "tok-1"}),
        ("Authorization: Token {TOKEN}", {"Authorization": "Token tok-1"}),
        ("Key {TOKEN}", {"Authorization": "Key tok-1"}),  # no colon -> Authorization
        ("", {"Authorization": "Bearer tok-1"}),  # custom without template -> default
    ],
)
def test_env_custom_template_matches_the_platform_transform(reader, template, expected) -> None:
    _env(reader, f"VENDOR_API_TOKEN=tok-1\nVENDOR_API_TOKEN_TYPE=custom\n"
                 f"VENDOR_API_TOKEN_TEMPLATE={template}\n")
    assert reader.api_token_headers("vendor-api") == expected


def test_derivation_matches_core_process_api_token_credential(reader) -> None:
    core = pytest.importorskip("app.services.credentials.credentials_service")
    transform = core.CredentialsService._process_api_token_credential
    for data in (
        {"api_token": "t"},
        {"api_token_type": "bearer", "api_token": "t"},
        {"api_token_type": "custom", "api_token_template": "X-Key: {TOKEN}", "api_token": "t"},
        {"api_token_type": "custom", "api_token_template": "Key {TOKEN}", "api_token": "t"},
        {"api_token_type": "custom", "api_token": "t"},
        # Empty strings in a raw payload follow core: not bearer, template as given.
        {"api_token_type": "", "api_token_template": "X-Key: {TOKEN}", "api_token": "t"},
        {"api_token_type": "", "api_token_template": "", "api_token": "t"},
    ):
        derived = reader._with_api_token_header(dict(data))
        assert {k: derived[k] for k in ("http_header_name", "http_header_value")} == transform(data)


def test_attached_header_pair_passes_through_unchanged(reader, monkeypatch) -> None:
    data = {"http_header_name": "X-API-Key", "http_header_value": "attached",
            "service_uri": "vendor-api"}
    _write(reader, [_VENDOR_SLOT],
           [{"name": "vendor-api", "type": "api_token", "service_uri": "vendor-api",
             "credential_data": data}])
    monkeypatch.setenv("VENDOR_API_TOKEN", "local-should-not-win")
    assert reader.require_credential("vendor-api") == data
    assert reader.api_token_headers("vendor-api") == {"X-API-Key": "attached"}


def test_api_token_headers_without_a_token_names_the_variable(reader) -> None:
    _env(reader, "VENDOR_API_TOKEN_TYPE=custom\nVENDOR_API_TOKEN_TEMPLATE=X-Key: {TOKEN}\n")
    with pytest.raises(reader.CredentialError) as exc:
        reader.api_token_headers("vendor-api")
    assert "VENDOR_API_TOKEN" in str(exc.value)
    assert "X-Key" not in str(exc.value)


def test_api_token_headers_with_an_empty_attached_value_does_not_point_at_env(reader) -> None:
    _write(reader, [_VENDOR_SLOT],
           [{"name": "vendor-api", "type": "api_token", "service_uri": "vendor-api",
             "credential_data": {"http_header_name": "Authorization", "http_header_value": ""}}])
    with pytest.raises(reader.CredentialError) as exc:
        reader.api_token_headers("vendor-api")
    assert "no token value" in str(exc.value)
    assert ".env" not in str(exc.value)


def test_api_token_headers_refuses_another_type(reader, monkeypatch) -> None:
    reader.MANIFEST.write_text(json.dumps({"credentials": [
        {"name": "Mailbox", "type": "email_imap", "env_prefix": "ERP_"}]}))
    monkeypatch.setenv("ERP_HOST", "imap.example.org")
    with pytest.raises(reader.CredentialError) as exc:
        reader.api_token_headers("Mailbox")
    assert "not 'api_token'" in str(exc.value)


# ---------------------------------------------------------------------------
# Credentials Lock (contract 1.29.0): the desktop loopback broker
# ---------------------------------------------------------------------------

_TOKEN = "broker-token-xyz"

_SLOTS = [
    {"name": "ERP DB", "type": "database", "service_uri": "erp", "env_prefix": "ERP_"},
    {"name": "CRM DB", "type": "database", "service_uri": "crm", "env_prefix": "CRM_"},
    {"name": "GCP", "type": "gcp_service_account", "service_uri": "gcp"},
]


def _erp_entry(password: str = "from-broker") -> dict:
    return {"id": "erp-1", "name": "ERP DB", "type": "database", "service_uri": "erp",
            "credential_data": {"password": password}}


class _BrokerHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:  # silence
        pass

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        self.server.hits.append({
            "method": self.command,
            "authorization": self.headers.get("Authorization"),
            "body": body,
        })
        status, payload = self.server.reply
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


_CODES = {423: "credential_locked", 401: "not_held", 403: "bad_host"}


@contextmanager
def _broker(entries: list[dict] | None = None, status: int = 200):
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _BrokerHandler)
    httpd.hits = []
    if status == 200:
        payload = {"credentials": entries if entries is not None else [], "generation": "g1"}
    else:
        payload = {"detail": {"code": _CODES.get(status, "error"), "message": f"refused {status}"}}
    httpd.reply = (status, payload)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()


def _url(httpd) -> str:
    return f"http://127.0.0.1:{httpd.server_address[1]}/credentials"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def locked(reader, monkeypatch: pytest.MonkeyPatch):
    """The reader with a manifest declaring three slots and a token set."""
    reader.MANIFEST.write_text(json.dumps({"credentials": _SLOTS}))
    monkeypatch.setenv("CINNA_CREDENTIALS_TOKEN", _TOKEN)
    return reader


def test_broker_answer_is_used_and_request_is_post_bearer_empty_object(
    locked, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _broker([_erp_entry()]) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        assert locked.get_credential("ERP DB", "password") == "from-broker"
        assert locked.require_slot("erp") == {"password": "from-broker"}
        assert len(httpd.hits) == 1  # the second read came from the cache
        hit = httpd.hits[0]
        assert hit["method"] == "POST"
        assert hit["authorization"] == f"Bearer {_TOKEN}"
        assert json.loads(hit["body"]) == {}


def test_broker_beats_env_and_dotenv_and_ignores_every_credentials_file(
    locked, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    injected = tmp_path / "injected.json"
    injected.write_text(json.dumps([_erp_entry("from-path")]))
    monkeypatch.setenv("CINNA_CREDENTIALS_PATH", str(injected))
    locked.CLOUD_CREDENTIALS.write_text(json.dumps([_erp_entry("from-cloud-file")]))
    (tmp_path / "credentials.json").write_text(
        json.dumps({"ERP DB": {"password": "from-legacy"}, "CRM DB": {"password": "legacy-crm"}})
    )
    locked.LOCAL_ENV.write_text("ERP_PASSWORD=from-dotenv\nCRM_PASSWORD=crm-dotenv\n")
    monkeypatch.setenv("ERP_PASSWORD", "from-env")
    with _broker([_erp_entry()]) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        assert locked.get_credential("ERP DB", "password") == "from-broker"
        # A slot the answer does not cover still falls back to env/.env, never to files.
        assert locked.get_credential("CRM DB", "password") == "crm-dotenv"
        monkeypatch.setenv("CRM_PASSWORD", "crm-env")
        assert locked.get_credential("CRM DB", "password") == "crm-env"


def test_broker_covered_slot_is_not_filled_from_env_when_entry_has_no_field(
    locked, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ERP_HOST", "env-host")
    with _broker([_erp_entry()]) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        assert locked.get_credential("ERP DB", "host") is None


def test_whitespace_url_counts_as_unset_and_files_are_read(
    locked, monkeypatch: pytest.MonkeyPatch
) -> None:
    locked.CLOUD_CREDENTIALS.write_text(json.dumps([_erp_entry("from-file")]))
    monkeypatch.setenv("CINNA_CREDENTIALS_URL", "   ")
    assert locked.get_credential("ERP DB", "password") == "from-file"


def test_without_url_behaviour_is_unchanged(locked, monkeypatch: pytest.MonkeyPatch) -> None:
    locked.CLOUD_CREDENTIALS.write_text(json.dumps([_erp_entry("from-file")]))
    monkeypatch.setenv("ERP_PASSWORD", "from-env")
    assert locked.get_credential("ERP DB", "password") == "from-file"
    assert locked._broker_cache == {}
    assert locked.get_credential("CRM DB", "password") is None


def test_url_set_without_token_is_a_plain_credential_error(
    locked, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CINNA_CREDENTIALS_TOKEN", "")
    monkeypatch.setenv("CINNA_CREDENTIALS_URL", "http://127.0.0.1:1/x")
    with pytest.raises(locked.CredentialError) as exc:
        locked.get_credential("ERP DB", "password")
    assert not isinstance(exc.value, locked.CredentialLocked)


def test_url_with_non_http_scheme_is_a_credential_error(
    locked, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CINNA_CREDENTIALS_URL", "file:///etc/passwd")
    with pytest.raises(locked.CredentialError, match="http"):
        locked.get_credential("ERP DB", "password")


def test_broker_answer_is_cached_for_five_seconds_then_refetched(
    locked, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert locked.BROKER_CACHE_SECONDS == 5.0
    clock = [1000.0]
    monkeypatch.setattr(locked, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    with _broker([_erp_entry()]) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        locked.get_credential("ERP DB", "password")
        clock[0] += 4.9
        locked.get_credential("ERP DB", "password")
        assert len(httpd.hits) == 1
        clock[0] += 0.2
        locked.get_credential("ERP DB", "password")
        assert len(httpd.hits) == 2


def test_423_raises_credential_locked_naming_the_slot_and_is_not_cached(
    locked, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _broker(status=423) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        with pytest.raises(locked.CredentialLocked) as exc:
            locked.get_credential("ERP DB", "password")
        assert "ERP DB" in str(exc.value)
        assert locked._broker_cache == {}
        # The user unlocks: the very next read asks again and succeeds.
        httpd.reply = (200, {"credentials": [_erp_entry()], "generation": "g1"})
        assert locked.get_credential("ERP DB", "password") == "from-broker"
        assert len(httpd.hits) == 2


def test_credential_locked_is_caught_as_credential_error_and_never_defaults(
    locked, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _broker(status=423) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        assert issubclass(locked.CredentialLocked, locked.CredentialError)
        with pytest.raises(locked.CredentialError):
            locked.require_slot("erp")
        with pytest.raises(locked.CredentialLocked):
            locked.get_credential("ERP DB", "password", required=False, default="x")
        with pytest.raises(locked.CredentialLocked):
            locked.has_credential("ERP DB")
        with pytest.raises(locked.CredentialLocked):
            locked.service_account_file_path("gcp")


@pytest.mark.parametrize("status", [401, 403])
def test_401_and_403_are_a_plain_credential_error_and_not_cached(
    locked, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    with _broker(status=status) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        with pytest.raises(locked.CredentialError, match=str(status)) as exc:
            locked.get_credential("ERP DB", "password")
        assert type(exc.value) is locked.CredentialError
        assert locked._broker_cache == {}


def test_503_with_plain_string_detail_is_a_credential_error_and_not_cached(
    locked, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _broker() as httpd:
        httpd.reply = (503, {"detail": "service unavailable"})
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        with pytest.raises(locked.CredentialError) as exc:
            locked.get_credential("ERP DB", "password")
        assert type(exc.value) is locked.CredentialError
        assert locked._broker_cache == {}


@pytest.mark.parametrize(
    "body", [b"<html>not json</html>", b"[1, 2]", b'{"generation": "g"}', b'{"credentials": "x"}']
)
def test_200_without_a_credentials_array_is_a_credential_error_and_not_cached(
    locked, monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    with _broker() as httpd:
        httpd.reply = (200, body)
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        with pytest.raises(locked.CredentialError) as exc:
            locked.get_credential("ERP DB", "password")
        assert type(exc.value) is locked.CredentialError
        assert locked._broker_cache == {}


def test_main_with_a_locked_broker_prints_the_message_and_returns_1(
    locked, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    with _broker(status=423) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        assert locked.main() == 1
        assert len(httpd.hits) == 1  # one prompt, not one per slot
    assert "locked" in capsys.readouterr().out


def test_main_with_a_401_returns_1_without_a_traceback(
    locked, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    with _broker(status=401) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        assert locked.main() == 1
    out = capsys.readouterr()
    assert "401" in out.out + out.err
    assert "Traceback" not in out.out + out.err


def test_connection_refused_raises_credential_locked(
    locked, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CINNA_CREDENTIALS_URL", f"http://127.0.0.1:{_free_port()}/credentials")
    with pytest.raises(locked.CredentialLocked, match="ERP DB"):
        locked.get_credential("ERP DB", "password")
    assert locked._broker_cache == {}


def test_broker_is_reached_even_when_http_proxy_points_at_a_dead_port(
    locked, monkeypatch: pytest.MonkeyPatch
) -> None:
    dead = f"http://127.0.0.1:{_free_port()}"
    for var in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(var, dead)
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setenv("NO_PROXY", "")
    with _broker([_erp_entry()]) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        assert locked.get_credential("ERP DB", "password") == "from-broker"
        assert len(httpd.hits) == 1


def test_locked_service_account_file_is_written_0600_in_0700_dir_and_removed_at_exit(
    locked, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    key = {"type": "service_account", "private_key": "pk"}
    entry = {"id": "gcp-1", "name": "GCP", "type": "gcp_service_account",
             "service_uri": "gcp", "service_account_file": key}
    scratch = tmp_path / "scratch"
    scratch.mkdir()  # Desktop makes the scratch root at unlock
    registered: list = []
    monkeypatch.setattr(locked, "atexit", types.SimpleNamespace(register=registered.append))
    monkeypatch.setenv("CINNA_CREDENTIALS_SCRATCH", str(scratch))
    with _broker([entry]) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        path = Path(locked.service_account_file_path("gcp"))
        again = Path(locked.service_account_file_path("GCP"))
    assert path == again == scratch / str(os.getpid()) / "gcp-1.json"
    assert json.loads(path.read_text()) == key
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert registered == [locked._remove_scratch_files]  # registered once only
    locked._remove_scratch_files()
    assert not path.exists()
    assert not path.parent.exists()


def test_locked_service_account_file_path_without_scratch_raises_and_writes_nothing(
    locked, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = {"id": "gcp-1", "name": "GCP", "type": "gcp_service_account",
             "service_uri": "gcp", "service_account_file": {"type": "service_account"}}
    with _broker([entry]) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        with pytest.raises(locked.CredentialError, match="CINNA_CREDENTIALS_SCRATCH"):
            locked.service_account_file_path("gcp")
    assert not locked._scratch_files


def test_missing_scratch_root_raises_credential_locked_and_creates_nothing(
    locked, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Desktop removed the scratch root at lock while a 200 is still cached.
    entry = {"id": "gcp-1", "name": "GCP", "type": "gcp_service_account",
             "service_uri": "gcp", "service_account_file": {"type": "service_account"}}
    scratch = tmp_path / "scratch"
    monkeypatch.setenv("CINNA_CREDENTIALS_SCRATCH", str(scratch))
    with _broker([entry]) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        with pytest.raises(locked.CredentialLocked, match="'gcp'"):
            locked.service_account_file_path("gcp")
    assert not scratch.exists()
    assert not (scratch / str(os.getpid())).exists()
    assert not locked._scratch_files


def test_scratch_root_removed_during_mkdir_raises_credential_locked(
    locked, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    entry = {"id": "gcp-1", "name": "GCP", "type": "gcp_service_account",
             "service_uri": "gcp", "service_account_file": {"type": "service_account"}}
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("CINNA_CREDENTIALS_SCRATCH", str(scratch))
    real_mkdir = Path.mkdir

    def _lock_then_mkdir(self, *args, **kwargs):
        if self.parent == scratch:
            scratch.rmdir()  # the lock lands between the check and the mkdir
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", _lock_then_mkdir)
    with _broker([entry]) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        with pytest.raises(locked.CredentialLocked, match="'gcp'"):
            locked.service_account_file_path("gcp")
    assert not scratch.exists()
    assert not locked._scratch_files


def test_404_is_a_plain_credential_error_and_not_cached(
    locked, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Desktop answers 404 when the lock is off, for an unknown agent, or when
    # the lock is turned off during a held read.
    with _broker(status=404) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        with pytest.raises(locked.CredentialError, match="404") as exc:
            locked.get_credential("ERP DB", "password")
        assert type(exc.value) is locked.CredentialError
        assert locked._broker_cache == {}
        with pytest.raises(locked.CredentialError, match="404"):
            locked.get_credential("ERP DB", "password")
        assert len(httpd.hits) == 2


def test_unsafe_entry_id_is_a_credential_error_and_nothing_is_written(
    locked, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    entry = {"id": "../x", "name": "GCP", "type": "gcp_service_account",
             "service_uri": "gcp", "service_account_file": {"type": "service_account"}}
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("CINNA_CREDENTIALS_SCRATCH", str(scratch))
    with _broker([entry]) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        with pytest.raises(locked.CredentialError):
            locked.service_account_file_path("gcp")
    assert not [p for p in scratch.rglob("*") if p.is_file()]
    assert not (tmp_path / "x.json").exists()


def test_cleanup_does_not_remove_scratch_files_registered_under_another_pid(
    locked, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    entry = {"id": "gcp-1", "name": "GCP", "type": "gcp_service_account",
             "service_uri": "gcp", "service_account_file": {"type": "service_account"}}
    pid = [os.getpid()]

    class _OsProxy:
        def __getattr__(self, name):
            if name == "getpid":
                return lambda: pid[0]
            return getattr(os, name)

    monkeypatch.setattr(locked, "atexit", types.SimpleNamespace(register=lambda fn: None))
    monkeypatch.setattr(locked, "os", _OsProxy())
    (tmp_path / "scratch").mkdir()
    monkeypatch.setenv("CINNA_CREDENTIALS_SCRATCH", str(tmp_path / "scratch"))
    with _broker([entry]) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        path = Path(locked.service_account_file_path("gcp"))
    assert path.is_file()
    pid[0] += 1  # a forked child inherits the registry but has another pid
    locked._remove_scratch_files()
    assert path.is_file()
    pid[0] -= 1  # the owner exits: now it is removed
    locked._remove_scratch_files()
    assert not path.exists()
