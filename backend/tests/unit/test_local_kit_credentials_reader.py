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
    for var in list(os.environ):
        if var.startswith(("CINNA_SLOTS_", "CINNA_CREDENTIALS_")):
            monkeypatch.delenv(var)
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
        ("pending_authorization", "the account has not been connected yet"),
        ("reauthorization_required", "the provider needs the account reconnected"),
        ("token_unavailable", "the provider did not issue a token just now; try again"),
        ("oauth_app_disabled", "an administrator disabled this OAuth application"),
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


def test_helper_version_is_1_39_0_and_not_ahead_of_the_contract_minor(reader) -> None:
    # HELPER_VERSION names the contract the helper last changed in; later
    # contracts that leave the helper alone do not move it. Its patch number may
    # run ahead: the desktop offers an update only when the version differs.
    assert reader.HELPER_VERSION == "1.39.0"
    if KIT_SOURCE == "docs":
        contract = (SCRIPT.parents[3] / "CONTRACT_VERSION").read_text().strip()
        as_tuple = lambda v: tuple(int(p) for p in v.split("."))  # noqa: E731
        assert as_tuple(contract)[0] == as_tuple(reader.HELPER_VERSION)[0]
        assert as_tuple(contract)[:2] >= as_tuple(reader.HELPER_VERSION)[:2]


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
        derived = reader._with_api_token_auth(dict(data))
        pair = ("http_header_name", "http_header_value")
        core_derived = transform(data)
        assert {k: derived[k] for k in pair} == {k: core_derived[k] for k in pair}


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
# api_token parameters and auth schemes (contract 1.39.0)
# ---------------------------------------------------------------------------

_BASIC_B64 = "Basic bWVAb3JnLmNvbTp0b2s="  # base64("me@org.com:tok")


def _slot_with(**extra) -> dict:
    return {**_VENDOR_SLOT, **extra}


def _env_slot(reader, text: str, **slot_extra) -> None:
    reader.MANIFEST.write_text(json.dumps({"credentials": [_slot_with(**slot_extra)]}))
    reader.LOCAL_ENV.write_text(text)


def _delivered(reader, data: dict) -> None:
    _write(reader, [_VENDOR_SLOT],
           [{"name": "vendor-api", "type": "api_token", "service_uri": "vendor-api",
             "credential_data": data}])


def test_env_basic_scheme_builds_the_byte_exact_basic_header(reader) -> None:
    _env_slot(reader, "VENDOR_API_TOKEN=tok\nVENDOR_API_TOKEN_TYPE=basic\n"
                      "VENDOR_BASIC_USERNAME=me@org.com\n")
    assert reader.api_token_headers("vendor-api") == {"Authorization": _BASIC_B64}
    assert reader.api_token_auth("vendor-api") == {
        "headers": {"Authorization": _BASIC_B64}, "query": {}}


def test_env_basic_username_may_reference_a_param(reader) -> None:
    _env_slot(reader, "VENDOR_API_TOKEN=tok\nVENDOR_API_TOKEN_TYPE=basic\n"
                      "VENDOR_BASIC_USERNAME={param.email}\nVENDOR_PARAM_EMAIL=me@org.com\n")
    assert reader.api_token_headers("vendor-api") == {"Authorization": _BASIC_B64}


def test_env_query_scheme_goes_to_query_and_headers_refuse(reader) -> None:
    _env_slot(reader, "VENDOR_API_TOKEN=tok-1\nVENDOR_API_TOKEN_TYPE=query\n"
                      "VENDOR_QUERY_PARAM_NAME=api_key\n")
    assert reader.api_token_auth("vendor-api") == {
        "headers": {}, "query": {"api_key": "tok-1"}}
    with pytest.raises(reader.CredentialError) as exc:
        reader.api_token_headers("vendor-api")
    assert str(exc.value) == "credential 'vendor-api' uses query auth; use api_token_auth()"
    assert "tok-1" not in str(exc.value)


def test_env_query_without_token_reports_query_auth_before_missing_token(reader) -> None:
    _env_slot(reader, "VENDOR_API_TOKEN_TYPE=query\nVENDOR_QUERY_PARAM_NAME=api_key\n")
    with pytest.raises(reader.CredentialError) as exc:
        reader.api_token_headers("vendor-api")
    assert "uses query auth" in str(exc.value)
    # api_token_auth has nothing to send: the missing-token error names the variable.
    with pytest.raises(reader.CredentialError) as exc:
        reader.api_token_auth("vendor-api")
    assert "VENDOR_API_TOKEN" in str(exc.value)


def test_env_params_fold_into_credential_param_and_custom_template(reader) -> None:
    _env_slot(reader, "VENDOR_API_TOKEN=tok-1\nVENDOR_API_TOKEN_TYPE=custom\n"
                      "VENDOR_API_TOKEN_TEMPLATE=X-Key: {TOKEN}:{param.org_id}\n"
                      "VENDOR_PARAM_ORG_ID=org-7\nVENDOR_PARAM_REGION=eu\n")
    assert reader.api_token_headers("vendor-api") == {"X-Key": "tok-1:org-7"}
    assert reader.credential_param("vendor-api", "org_id") == "org-7"
    assert reader.credential_param("vendor-api", "region") == "eu"
    cfg = reader.require_credential("vendor-api")
    assert cfg["params"] == {"org_id": "org-7", "region": "eu"}
    assert cfg["secret_param_keys"] == []
    assert cfg["auth_scheme"] == "custom"


def test_env_declared_secret_field_marks_the_param_secret(reader) -> None:
    _env_slot(reader, "VENDOR_API_TOKEN=tok\nVENDOR_PARAM_ORG_ID=org-7\n"
                      "VENDOR_PARAM_SIGNING=s3cret\n",
              declared_fields=[{"key": "signing", "secret": True},
                               {"key": "org_id", "secret": False}])
    cfg = reader.require_credential("vendor-api")
    assert cfg["secret_param_keys"] == ["signing"]
    assert reader.credential_param("vendor-api", "signing") == "s3cret"


def test_env_credential_param_missing_names_the_slot_key_and_variable(reader) -> None:
    _env_slot(reader, "VENDOR_API_TOKEN=tok\n")
    with pytest.raises(reader.CredentialError) as exc:
        reader.credential_param("vendor-api", "org_id")
    assert str(exc.value) == (
        "credential 'vendor-api' has no parameter 'org_id'. "
        "Add it under Advanced parameters. In credentials/.env set VENDOR_PARAM_ORG_ID.")
    assert reader.credential_param("vendor-api", "org_id", required=False) is None


def test_env_credential_param_with_an_empty_value_counts_as_missing(reader) -> None:
    _env_slot(reader, "VENDOR_API_TOKEN=tok\nVENDOR_PARAM_ORG_ID=\n")
    with pytest.raises(reader.CredentialError):
        reader.credential_param("vendor-api", "org_id")
    assert reader.credential_param("vendor-api", "org_id", required=False) is None


def test_credential_param_on_an_unconfigured_slot(reader) -> None:
    _env_slot(reader, "")
    with pytest.raises(reader.CredentialError) as exc:
        reader.credential_param("vendor-api", "org_id")
    assert "not configured" in str(exc.value)
    assert reader.credential_param("vendor-api", "org_id", required=False) is None


def test_delivered_params_basic_and_query_pass_through(reader) -> None:
    _delivered(reader, {
        "http_header_name": "Authorization", "http_header_value": _BASIC_B64,
        "http_query_name": None, "http_query_value": None,
        "auth_scheme": "basic", "params": {"org_id": "org-7"}, "secret_param_keys": [],
        "service_uri": "vendor-api"})
    assert reader.api_token_auth("vendor-api") == {
        "headers": {"Authorization": _BASIC_B64}, "query": {}}
    assert reader.credential_param("vendor-api", "org_id") == "org-7"
    # A local variable never overrides a delivered entry.
    os.environ["VENDOR_PARAM_ORG_ID"] = "local"
    try:
        assert reader.credential_param("vendor-api", "org_id") == "org-7"
    finally:
        del os.environ["VENDOR_PARAM_ORG_ID"]


def test_delivered_query_credential(reader) -> None:
    _delivered(reader, {
        "http_header_name": None, "http_header_value": None,
        "http_query_name": "api_key", "http_query_value": "tok-1",
        "auth_scheme": "query", "params": {}, "secret_param_keys": [],
        "service_uri": "vendor-api"})
    assert reader.api_token_auth("vendor-api") == {
        "headers": {}, "query": {"api_key": "tok-1"}}
    with pytest.raises(reader.CredentialError, match="uses query auth; use api_token_auth"):
        reader.api_token_headers("vendor-api")
    with pytest.raises(reader.CredentialError, match="no parameter 'org_id'") as exc:
        reader.credential_param("vendor-api", "org_id")
    assert ".env" not in str(exc.value)  # delivered: no .env hint


def test_delivered_old_shape_row_without_auth_scheme_is_header_only(reader) -> None:
    # V10: a platform older than 1.39.0 delivered only the header pair.
    _delivered(reader, {"http_header_name": "X-API-Key", "http_header_value": "old",
                        "service_uri": "vendor-api"})
    assert reader.api_token_auth("vendor-api") == {
        "headers": {"X-API-Key": "old"}, "query": {}}
    assert reader.api_token_headers("vendor-api") == {"X-API-Key": "old"}
    assert reader.credential_param("vendor-api", "x", required=False) is None
    with pytest.raises(reader.CredentialError, match="no parameter 'x'"):
        reader.credential_param("vendor-api", "x")


def test_delivered_old_shape_query_pair_without_scheme_is_query_auth(reader) -> None:
    _delivered(reader, {"http_query_name": "k", "http_query_value": "v",
                        "service_uri": "vendor-api"})
    assert reader.api_token_auth("vendor-api")["query"] == {"k": "v"}
    with pytest.raises(reader.CredentialError, match="uses query auth"):
        reader.api_token_headers("vendor-api")


def test_delivered_entry_without_a_token_value_does_not_point_at_env(reader) -> None:
    _delivered(reader, {"http_header_name": None, "http_header_value": None,
                        "http_query_name": "k", "http_query_value": "",
                        "auth_scheme": "query", "params": {}, "service_uri": "vendor-api"})
    with pytest.raises(reader.CredentialError) as exc:
        reader.api_token_auth("vendor-api")
    assert "no token value" in str(exc.value)
    assert ".env" not in str(exc.value)


def test_api_token_auth_refuses_another_type(reader, monkeypatch) -> None:
    reader.MANIFEST.write_text(json.dumps({"credentials": [
        {"name": "Mailbox", "type": "email_imap", "env_prefix": "ERP_"}]}))
    monkeypatch.setenv("ERP_HOST", "imap.example.org")
    with pytest.raises(reader.CredentialError, match="not 'api_token'"):
        reader.api_token_auth("Mailbox")


def test_api_token_auth_on_an_unconfigured_slot_is_a_credential_error(reader) -> None:
    _env_slot(reader, "")
    with pytest.raises(reader.CredentialError, match="not configured"):
        reader.api_token_auth("vendor-api")


def test_broker_delivered_api_token_with_params(locked, monkeypatch) -> None:
    reader = locked
    reader.MANIFEST.write_text(json.dumps({"credentials": [_VENDOR_SLOT]}))
    entry = {"name": "vendor-api", "type": "api_token", "service_uri": "vendor-api",
             "credential_data": {
                 "http_header_name": "Authorization", "http_header_value": _BASIC_B64,
                 "http_query_name": None, "http_query_value": None,
                 "auth_scheme": "basic", "params": {"org_id": "org-7"},
                 "secret_param_keys": []}}
    with _broker([entry]) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        monkeypatch.setenv("CINNA_CREDENTIALS_TOKEN", _TOKEN)
        assert reader.api_token_auth("vendor-api") == {
            "headers": {"Authorization": _BASIC_B64}, "query": {}}
        assert reader.credential_param("vendor-api", "org_id") == "org-7"


_PARITY_CASES = [
    {"api_token": "tok"},
    {"api_token_type": "bearer", "api_token": "tok"},
    {"api_token_type": "custom", "api_token_template": "X-Key: {TOKEN}", "api_token": "tok"},
    {"api_token_type": "custom", "api_token_template": "Key {TOKEN}", "api_token": "tok"},
    {"api_token_type": "custom", "api_token_template": "X: {TOKEN}-{param.a}-{param.gone}",
     "api_token": "tok", "params": [{"key": "a", "value": "1", "secret": True}]},
    {"api_token_type": "custom", "api_token": "tok"},
    {"api_token_type": "weird", "api_token": "tok"},
    {"api_token_type": "", "api_token": "tok"},
    {"api_token_type": "basic", "basic_username": "me@org.com", "api_token": "tok"},
    {"api_token_type": "basic", "basic_username": "{param.u}:{TOKEN}", "api_token": "tok",
     "params": [{"key": "u", "value": "me", "secret": False}]},
    {"api_token_type": "basic", "api_token": "tok"},
    {"api_token_type": "query", "query_param_name": "api_key", "api_token": "tok",
     "params": [{"key": "a", "value": None, "secret": True}, {"key": "a", "value": "2"}]},
    {"api_token_type": "query", "api_token": "tok"},
    {"api_token_type": "custom", "api_token_template": None, "api_token": "tok"},
]


@pytest.mark.parametrize("data", _PARITY_CASES)
def test_kit_derivation_matches_core_api_token_auth_derive(reader, data) -> None:
    core = pytest.importorskip("app.services.credentials.api_token_auth")
    expected = core.derive(dict(data))
    got = reader._derive_api_token(dict(data))
    assert got == expected


def test_basic_header_is_byte_exact_in_kit_and_core(reader) -> None:
    data = {"api_token_type": "basic", "basic_username": "me@org.com", "api_token": "tok"}
    assert reader._derive_api_token(data)["http_header_value"] == _BASIC_B64
    core = pytest.importorskip("app.services.credentials.api_token_auth")
    assert core.derive(data)["http_header_value"] == _BASIC_B64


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


# ---------------------------------------------------------------------------
# `file` credentials (contract 1.30.0): credential_file_path / credential_file_bytes
# ---------------------------------------------------------------------------

import base64  # noqa: E402


def _file_entry(cid: str, filename: str, *, service_uri: str | None = None,
                content: bytes | None = b"payload", name: str | None = None,
                file_path: str | None = "auto", extra: dict | None = None) -> dict:
    """A delivered `file` entry; writes the bytes under credentials/files/ when given."""
    data: dict = {"filename": filename, "size": len(content or b"")}
    if file_path == "auto":
        file_path = f"credentials/files/{cid}/{filename}"
    if file_path is not None:
        data["file_path"] = file_path
    entry = {"id": cid, "name": name or f"cred {cid}", "type": "file",
             "service_uri": service_uri, "credential_data": data}
    entry.update(extra or {})
    return entry


def _disk_file(reader, cid: str, filename: str, content: bytes) -> None:
    target = reader.AGENT_ROOT / "credentials" / "files" / cid / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)


def test_file_credential_resolves_by_slot_id_and_filename(reader) -> None:
    _write(
        reader,
        [{"name": "Signing key", "type": "file", "service_uri": "signing"}],
        [
            _file_entry("file-a", "a.pem", service_uri="signing"),
            _file_entry("file-b", "b.pem"),
            _file_entry("file-c", "c.pem"),
        ],
    )
    for cid, name, body in (("file-a", "a.pem", b"A"), ("file-b", "b.pem", b"B"),
                            ("file-c", "c.pem", b"C")):
        _disk_file(reader, cid, name, body)

    assert reader.credential_file_bytes("Signing key") == b"A"   # manifest slot name
    assert reader.credential_file_bytes("signing") == b"A"       # service_uri
    assert reader.credential_file_bytes("file-b") == b"B"        # credential id
    assert reader.credential_file_bytes("c.pem") == b"C"         # original filename
    path = Path(reader.credential_file_path("file-b"))
    assert path == (reader.AGENT_ROOT / "credentials" / "files" / "file-b" / "b.pem").resolve()
    assert path.read_bytes() == b"B"


def test_file_credential_precedence_slot_then_filename_then_id_then_entry_filename(reader) -> None:
    # name "k" is: the slot's service_uri (entry S), an id (entry I), a filename (entry F).
    slots = [{"name": "Key", "type": "file", "service_uri": "k"}]
    entries = [
        _file_entry("k", "i.bin"),
        _file_entry("file-s", "s.bin", service_uri="k"),
        _file_entry("file-f", "k"),
    ]
    _write(reader, slots, entries)
    for e in entries:
        _disk_file(reader, e["id"], e["credential_data"]["filename"], e["id"].encode())
    assert reader.credential_file_bytes("k") == b"file-s"          # slot beats id and filename

    # Manifest slot `filename` beats id and entry filename (no slot-lookup match).
    slots = [{"name": "Key", "type": "file", "service_uri": "other", "filename": "wanted.bin"}]
    entries = [
        _file_entry("file-w", "wanted.bin"),
        _file_entry("file-i", "z.bin"),
    ]
    _write(reader, slots, entries)
    for e in entries:
        _disk_file(reader, e["id"], e["credential_data"]["filename"], e["id"].encode())
    assert reader.credential_file_bytes("Key") == b"file-w"

    # id beats entry filename.
    _write(reader, [], [_file_entry("dup", "x.bin"), _file_entry("file-n", "dup")])
    _disk_file(reader, "dup", "x.bin", b"by-id")
    _disk_file(reader, "file-n", "dup", b"by-filename")
    assert reader.credential_file_bytes("dup") == b"by-id"


def test_file_credential_ambiguous_match_raises_instead_of_guessing(reader) -> None:
    entries = [_file_entry("file-a", "same.txt"), _file_entry("file-b", "same.txt")]
    _write(reader, [], entries)
    for e in entries:
        _disk_file(reader, e["id"], "same.txt", b"x")
    with pytest.raises(reader.CredentialError, match="matches several secret files") as exc:
        reader.credential_file_path("same.txt")
    assert "file-a" in str(exc.value) and "file-b" in str(exc.value)
    with pytest.raises(reader.CredentialError, match="matches several secret files"):
        reader.credential_file_bytes("same.txt")
    # Asking by id is unambiguous.
    assert reader.credential_file_bytes("file-a") == b"x"


def test_file_credential_missing_escaping_and_unlisted_files(reader, tmp_path: Path) -> None:
    (tmp_path / "outside.txt").write_bytes(b"outside")
    _write(
        reader,
        [],
        [
            _file_entry("gone", "gone.txt"),                                        # no file on disk
            _file_entry("esc", "esc.txt", file_path="outside.txt"),                 # outside credentials/
            _file_entry("esc2", "esc2.txt", file_path="credentials/../outside.txt"),
            _file_entry("nopath", "nopath.txt", file_path=None),
        ],
    )
    for name in ("gone",):
        with pytest.raises(reader.CredentialError, match="is missing"):
            reader.credential_file_path(name)
        with pytest.raises(reader.CredentialError, match="is missing"):
            reader.credential_file_bytes(name)
    for name in ("esc", "esc2"):
        with pytest.raises(reader.CredentialError, match="is outside credentials/"):
            reader.credential_file_path(name)
        with pytest.raises(reader.CredentialError, match="is outside credentials/"):
            reader.credential_file_bytes(name)
    with pytest.raises(reader.CredentialError, match="has no secret file"):
        reader.credential_file_path("nopath")

    # A loose file in credentials/ that no entry names is never found (D12).
    (reader.AGENT_ROOT / "credentials" / "loose.txt").write_bytes(b"loose")
    with pytest.raises(reader.CredentialError, match="not configured"):
        reader.credential_file_path("loose.txt")


def test_file_credential_ignores_non_file_entries_and_placeholders(reader) -> None:
    _write(
        reader,
        [],
        [
            {"id": "tok", "name": "tok", "type": "api_token", "service_uri": "pick",
             "credential_data": {"filename": "x.txt"}},
            _file_entry("ph", "ph.txt", service_uri="pick", extra={"is_placeholder": True}),
        ],
    )
    with pytest.raises(reader.CredentialError, match="not configured"):
        reader.credential_file_path("pick")
    with pytest.raises(reader.CredentialError, match="not configured"):
        reader.credential_file_path("tok")


def _inline(cid: str, filename: str, content: bytes, **kw) -> dict:
    entry = _file_entry(cid, filename, **kw)
    entry["secret_file"] = {"filename": filename, "content_base64": base64.b64encode(content).decode()}
    entry["credential_data"].pop("file_path", None)
    return entry


def test_locked_secret_file_is_written_to_scratch_with_private_modes_and_removed_at_exit(
    locked, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    registered: list = []
    monkeypatch.setattr(locked, "atexit", types.SimpleNamespace(register=registered.append))
    monkeypatch.setenv("CINNA_CREDENTIALS_SCRATCH", str(scratch))
    entry = _inline("file-1", "client.pem", b"\x00pem-bytes")
    with _broker([entry]) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        path = Path(locked.credential_file_path("file-1"))
        again = Path(locked.credential_file_path("client.pem"))
    assert path == again == scratch / str(os.getpid()) / "file-1" / "client.pem"
    assert path.read_bytes() == b"\x00pem-bytes"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.parent.parent.stat().st_mode) == 0o700
    assert registered == [locked._remove_scratch_files]
    locked._remove_scratch_files()
    assert not path.exists()
    assert not path.parent.exists()


def test_locked_secret_file_bytes_writes_nothing(
    locked, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("CINNA_CREDENTIALS_SCRATCH", str(scratch))
    with _broker([_inline("file-1", "client.pem", b"bytes-only")]) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        assert locked.credential_file_bytes("client.pem") == b"bytes-only"
    assert list(scratch.iterdir()) == []
    assert not locked._scratch_files


def test_locked_secret_file_path_without_scratch_or_with_missing_root(
    locked, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    entry = _inline("file-1", "client.pem", b"x")
    with _broker([entry]) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        with pytest.raises(locked.CredentialError, match="CINNA_CREDENTIALS_SCRATCH") as exc:
            locked.credential_file_path("file-1")
        assert not isinstance(exc.value, locked.CredentialLocked)
        assert not locked._scratch_files

        scratch = tmp_path / "scratch"   # never created: Desktop removed it at lock
        monkeypatch.setenv("CINNA_CREDENTIALS_SCRATCH", str(scratch))
        with pytest.raises(locked.CredentialLocked):
            locked.credential_file_path("file-1")
    assert not scratch.exists()
    assert not locked._scratch_files


@pytest.mark.parametrize("bad", ["../escape.txt", "cert.pem\n"])
def test_locked_secret_file_with_unsafe_inline_filename_is_refused(
    locked, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad: str
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("CINNA_CREDENTIALS_SCRATCH", str(scratch))
    entry = _inline("file-1", "ok.txt", b"x")
    entry["secret_file"]["filename"] = bad
    with _broker([entry]) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        with pytest.raises(locked.CredentialError, match="not a safe file name"):
            locked.credential_file_path("file-1")
    assert list(scratch.rglob("*")) == []


# --- CINNA_SLOTS_* names, with the older CINNA_CREDENTIALS_* as fallback ------


@pytest.mark.parametrize(
    "new_value,old_value,expected",
    [
        ("new", None, "new"),
        ("new", "old", "new"),
        (None, "old", "old"),
        ("", "old", "old"),
        ("   ", "old", "old"),
    ],
)
def test_injected_file_variable_names(
    locked, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, new_value, old_value, expected
) -> None:
    for name, value, var in (
        ("new", new_value, "CINNA_SLOTS_FILE"),
        ("old", old_value, "CINNA_CREDENTIALS_PATH"),
    ):
        if value is None:
            continue
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps([_erp_entry(f"from-{name}")]))
        monkeypatch.setenv(var, str(path) if value.strip() else value)
    assert locked.get_credential("ERP DB", "password") == f"from-{expected}"


@pytest.mark.parametrize("old_url", [None, "http://127.0.0.1:1/old"])
def test_new_broker_url_and_bearer_are_read_and_win(
    locked, monkeypatch: pytest.MonkeyPatch, old_url
) -> None:
    monkeypatch.delenv("CINNA_CREDENTIALS_TOKEN")
    if old_url:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", old_url)
        monkeypatch.setenv("CINNA_CREDENTIALS_TOKEN", "old-bearer")
    monkeypatch.setenv("CINNA_SLOTS_BEARER", _TOKEN)
    with _broker([_erp_entry()]) as httpd:
        monkeypatch.setenv("CINNA_SLOTS_BROKER_URL", _url(httpd))
        assert locked.get_credential("ERP DB", "password") == "from-broker"
        assert [hit["authorization"] for hit in httpd.hits] == [f"Bearer {_TOKEN}"]


@pytest.mark.parametrize("status", [None, 423, 401])  # None: nothing listens
def test_new_broker_url_alone_locks_out_every_file_and_env_source(
    locked, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status
) -> None:
    monkeypatch.delenv("CINNA_CREDENTIALS_TOKEN")
    injected = tmp_path / "injected.json"
    injected.write_text(json.dumps([_erp_entry("from-slots-file")]))
    monkeypatch.setenv("CINNA_SLOTS_FILE", str(injected))
    locked.CLOUD_CREDENTIALS.write_text(json.dumps([_erp_entry("from-cloud-file")]))
    (tmp_path / "credentials.json").write_text(
        json.dumps({"ERP DB": {"password": "from-legacy"}})
    )
    locked.LOCAL_ENV.write_text("ERP_PASSWORD=from-dotenv\n")
    monkeypatch.setenv("CINNA_SLOTS_BEARER", _TOKEN)
    error = locked.CredentialLocked if status in (None, 423) else locked.CredentialError

    def assert_raises() -> None:
        with pytest.raises(error):
            locked.get_credential("ERP DB", "password")
        with pytest.raises(error):
            locked.get_credential("ERP DB", "password", required=False, default="d")

    if status is None:
        monkeypatch.setenv(
            "CINNA_SLOTS_BROKER_URL", f"http://127.0.0.1:{_free_port()}/credentials"
        )
        assert_raises()
    else:
        with _broker(status=status) as httpd:
            monkeypatch.setenv("CINNA_SLOTS_BROKER_URL", _url(httpd))
            assert_raises()
            assert httpd.hits
    assert locked._broker_cache == {}


def test_new_broker_url_with_the_old_bearer(
    locked, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _broker([_erp_entry()]) as httpd:
        monkeypatch.setenv("CINNA_SLOTS_BROKER_URL", _url(httpd))
        assert locked.get_credential("ERP DB", "password") == "from-broker"
        assert [hit["authorization"] for hit in httpd.hits] == [f"Bearer {_TOKEN}"]


def test_empty_new_broker_url_and_bearer_fall_back_to_the_old(
    locked, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CINNA_SLOTS_BROKER_URL", "  ")
    monkeypatch.setenv("CINNA_SLOTS_BEARER", "")
    with _broker([_erp_entry()]) as httpd:
        monkeypatch.setenv("CINNA_CREDENTIALS_URL", _url(httpd))
        assert locked.get_credential("ERP DB", "password") == "from-broker"
        assert [hit["authorization"] for hit in httpd.hits] == [f"Bearer {_TOKEN}"]


@pytest.mark.parametrize(
    "new_value,old_set,expected",
    [
        ("new", False, "new"),
        ("new", True, "new"),
        (None, True, "old"),
        ("", True, "old"),
        ("   ", True, "old"),
    ],
)
def test_scratch_variable_names(
    locked, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, new_value, old_set, expected
) -> None:
    for name in ("new", "old"):
        (tmp_path / name).mkdir()
    if new_value is not None:
        value = str(tmp_path / "new") if new_value.strip() else new_value
        monkeypatch.setenv("CINNA_SLOTS_SCRATCH", value)
    if old_set:
        monkeypatch.setenv("CINNA_CREDENTIALS_SCRATCH", str(tmp_path / "old"))
    path = locked._write_scratch_file("gcp", "cred-1", {"k": "v"})
    assert path.parent.parent == tmp_path / expected
    locked._remove_scratch_files()
