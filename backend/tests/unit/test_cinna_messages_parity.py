"""
Cinna messages parity ratchet (user messages step 2, plan §5.2, T4).

The agent environment's ``messages_send`` equals ``messages.schema.json``,
read here independently of the code under test:

* the Claude Code binding registers the schema's description and input
  schema, with ``reply_to`` from ``x-conditional-properties`` only when the
  verified session context names an ``opened_message_id``;
* conversation mode adds the ``messages`` toolset only when the verified
  context carries ``messages_send: true``; building mode never;
* the OpenCode bridge lists the tool in every conversation chat, never with
  ``reply_to``, and never in building mode;
* the client turns the backend's answers into the kit's result JSON
  (``pending`` / ``failed``, ``isError`` false);
* names, ``PROTOCOL_FILES``, the backend route model and the prompt line.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
from pathlib import Path

import httpx
import pytest

_BACKEND = Path(__file__).parents[2]
_TEMPLATES = _BACKEND / "app" / "env-templates"
_KIT_SNAPSHOT = _TEMPLATES / "platform-knowledge-env" / "app" / "workspace" / "knowledge" / "local-kit"
_SCHEMA = _KIT_SNAPSHOT / "protocols" / "messages.schema.json"
_CORE_SERVER = _TEMPLATES / "app_core_base" / "core" / "server"
_BRIDGE = _CORE_SERVER / "tools" / "mcp_bridge" / "cinna_server.py"

SESSION_ID = "8a7c5a52-6f1e-4f4b-9a39-1d2f4c3b2a10"
DRAFT_ID = "0b8f8c43-2a55-4a1e-9f0e-5e3c1f0d9e21"


@pytest.fixture(scope="module")
def schema() -> dict:
    return json.loads(_SCHEMA.read_text(encoding="utf-8"))


def _with_reply_to(schema: dict) -> dict:
    base = schema["tools"]["messages_send"]["inputSchema"]
    conditional = schema["x-conditional-properties"]["reply_to"]["schema"]
    return {**base, "properties": {**base["properties"], "reply_to": conditional}}


# ── Toolset selection (Claude Code) ──────────────────────────────────────


def _toolsets_for():
    source = (_CORE_SERVER / "adapters" / "claude_code_sdk_adapter.py").read_text(encoding="utf-8")
    namespace: dict = {}
    start = source.index("def cinna_toolsets_for_mode")
    end = source.index("\ndef ", start + 1)
    exec(source[start:end], namespace)  # noqa: S102 — a pure function lifted from the adapter
    return namespace["cinna_toolsets_for_mode"]


def test_conversation_adds_messages_only_with_the_flag():
    toolsets_for = _toolsets_for()
    assert toolsets_for("conversation") == ("tasks", "artifacts")
    assert toolsets_for("conversation", {"messages_send": True}) == ("tasks", "artifacts", "messages")
    assert toolsets_for("conversation", {"messages_send": False}) == ("tasks", "artifacts")
    assert toolsets_for("conversation", {"messages_send": "true"}) == ("tasks", "artifacts")
    assert toolsets_for("conversation", {"dashboard_id": "d", "messages_send": True}) == (
        "tasks", "artifacts", "dashboards", "messages",
    )
    assert "messages" not in toolsets_for("building", {"messages_send": True})
    assert "messages" not in toolsets_for("building", {"messages_send": True}, has_agent_api=True)


# ── Claude Code binding ──────────────────────────────────────────────────


@pytest.fixture()
def fake_claude_sdk(monkeypatch):
    registered: list[dict] = []

    def tool(name, description, input_schema, *_args, **_kwargs):
        def wrap(handler):
            entry = {"name": name, "description": description, "inputSchema": input_schema, "handler": handler}
            registered.append(entry)
            return entry
        return wrap

    module = types.ModuleType("claude_agent_sdk")
    module.tool = tool
    module.create_sdk_mcp_server = lambda **kwargs: kwargs
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", module)
    monkeypatch.delitem(sys.modules, "core.server.tools.cinna_tasks_claude", raising=False)
    return registered


def test_claude_binding_serves_the_kit_schema_without_reply_to(fake_claude_sdk, schema):
    from core.server.tools.cinna_tasks_claude import build_cinna_server

    _server, allowed = build_cinna_server(("messages",), session_context={"messages_send": True})

    [registered] = fake_claude_sdk
    spec = schema["tools"]["messages_send"]
    assert registered["name"] == "messages_send"
    assert registered["description"] == spec["description"]
    assert registered["inputSchema"] == spec["inputSchema"]
    assert "reply_to" not in registered["inputSchema"]["properties"]
    assert allowed == ["mcp__cinna__messages_send"]


def test_claude_binding_adds_reply_to_in_a_chat_with_an_opened_message(fake_claude_sdk, schema):
    from core.server.tools.cinna_tasks_claude import build_cinna_server

    build_cinna_server(
        ("messages",), session_context={"messages_send": True, "opened_message_id": "m-1"},
    )

    [registered] = fake_claude_sdk
    assert registered["inputSchema"] == _with_reply_to(schema)
    assert "reply_to" not in registered["inputSchema"]["required"]
    # The loaded schema itself is untouched.
    assert "reply_to" not in schema["tools"]["messages_send"]["inputSchema"]["properties"]


@pytest.mark.usefixtures("fake_claude_sdk")
def test_claude_handler_returns_a_normal_result(monkeypatch):
    from core.server.tools import cinna_messages_protocol as proto
    from core.server.tools.cinna_tasks_claude import build_cinna_tools

    monkeypatch.setattr(
        proto.CinnaMessagesClient, "call",
        lambda self, name, args, session_id: (proto._result("failed", "No."), False),
    )
    [tool] = build_cinna_tools(toolsets=("messages",))
    result = asyncio.run(tool["handler"]({"to": "Anna", "title": "T", "summary": "S", "body": ""}))
    assert "is_error" not in result
    assert json.loads(result["content"][0]["text"]) == {"status": "failed", "message": "No."}


# ── OpenCode binding ─────────────────────────────────────────────────────


def _load_bridge():
    spec = importlib.util.spec_from_file_location("cinna_server_messages_under_test", _BRIDGE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _list_tools(server):
    import mcp.types as mcp_types

    handler = server.request_handlers[mcp_types.ListToolsRequest]
    return asyncio.run(handler(mcp_types.ListToolsRequest(method="tools/list"))).root.tools


def test_opencode_bridge_lists_messages_send_in_conversation_without_reply_to(monkeypatch, schema):
    monkeypatch.setenv("CINNA_OPENCODE_MODE", "conversation")
    tools = {t.name: t for t in _list_tools(_load_bridge().build_server())}

    spec = schema["tools"]["messages_send"]
    assert tools["messages_send"].description == spec["description"]
    assert tools["messages_send"].inputSchema == spec["inputSchema"]
    assert "reply_to" not in tools["messages_send"].inputSchema["properties"]


def test_opencode_bridge_hides_messages_send_in_building_mode(monkeypatch):
    monkeypatch.setenv("CINNA_OPENCODE_MODE", "building")
    assert "messages_send" not in {t.name for t in _list_tools(_load_bridge().build_server())}


def test_opencode_bridge_without_mode_falls_back_to_the_context_flag(monkeypatch, tmp_path):
    monkeypatch.delenv("CINNA_OPENCODE_MODE", raising=False)
    bridge = _load_bridge()
    context_path = tmp_path / "session_context.json"
    monkeypatch.setattr(bridge, "SESSION_CONTEXT_PATH", context_path)

    context_path.write_text(json.dumps({"backend_session_id": "s", "messages_send": False}))
    assert "messages_send" not in {t.name for t in _list_tools(bridge.build_server())}
    context_path.write_text(json.dumps({"backend_session_id": "s", "messages_send": True}))
    assert "messages_send" in {t.name for t in _list_tools(bridge.build_server())}


def _call(server, name: str, arguments: dict):
    import mcp.types as mcp_types

    handler = server.request_handlers[mcp_types.CallToolRequest]
    return asyncio.run(handler(mcp_types.CallToolRequest(
        method="tools/call", params=mcp_types.CallToolRequestParams(name=name, arguments=arguments),
    ))).root


def test_opencode_bridge_routes_to_the_messages_client_with_the_calling_session(monkeypatch, tmp_path):
    monkeypatch.setenv("CINNA_OPENCODE_MODE", "conversation")
    bridge = _load_bridge()
    context_path = tmp_path / "session_context.json"
    monkeypatch.setattr(bridge, "SESSION_CONTEXT_PATH", context_path)
    context_path.write_text(json.dumps({"backend_session_id": "shared"}))
    (tmp_path / "session_context").mkdir()
    (tmp_path / "session_context" / "ses_1.json").write_text(json.dumps({"backend_session_id": SESSION_ID}))
    calls: list[tuple[str, dict, str | None]] = []

    class _Recorder:
        def call(self, name, args, session_id):
            calls.append((name, args, session_id))
            return json.dumps({"status": "failed", "message": "Not here."}), False

    server = bridge.build_server(messages_client=_Recorder())
    args = {"to": "Anna", "title": "Q3", "summary": "S", "body": "", bridge.SESSION_ARG: "ses_1"}
    result = _call(server, "messages_send", args)

    assert result.isError is False
    assert json.loads(result.content[0].text) == {"status": "failed", "message": "Not here."}
    assert calls == [("messages_send", {"to": "Anna", "title": "Q3", "summary": "S", "body": ""}, SESSION_ID)]

    # reply_to is not in OpenCode's schema: refused before any call.
    refused = _call(server, "messages_send", {"to": "A", "title": "T", "summary": "S", "body": "", "reply_to": "m"})
    assert refused.isError is True
    assert len(calls) == 1


# ── Client ───────────────────────────────────────────────────────────────


def _client(monkeypatch, handler):
    from core.server.tools import cinna_messages_protocol as proto

    seen: list[httpx.Request] = []

    def transport(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    real_client = httpx.Client
    monkeypatch.setattr(
        proto.httpx, "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(transport), **kwargs),
    )
    return proto.CinnaMessagesClient(backend_url="http://backend", auth_token="tok", env_id="env-1"), seen


_ARGS = {"to": "Anna", "title": "Q3 report", "summary": "Please finish.", "body": "# Goal"}


def test_client_posts_the_route_payload_and_returns_pending(monkeypatch):
    message = "Prepared a message to Anna Lee (anna@example.com) for the user to approve."
    client, seen = _client(monkeypatch, lambda _r: httpx.Response(
        201, json={"status": "pending", "draft_id": DRAFT_ID, "message": message},
    ))
    text, is_error = client.call(
        "messages_send",
        {**_ARGS, "files": ["/app/workspace/reports/q3.pdf", "./app-data/storage/out.csv"], "reply_to": None},
        SESSION_ID,
    )

    assert is_error is False
    assert json.loads(text) == {"status": "pending", "message": message, "draft_id": DRAFT_ID}
    [request] = seen
    assert request.url.path == "/api/v1/agent/messages/drafts"
    assert request.headers["Authorization"] == "Bearer tok"
    assert request.headers["X-Agent-Env-Id"] == "env-1"
    assert json.loads(request.content) == {
        **_ARGS, "files": ["reports/q3.pdf", "app-data/storage/out.csv"], "session_id": SESSION_ID,
    }


@pytest.mark.parametrize(
    "status, body, expected",
    [
        (403, {"detail": "not_owner_run"},
         "Sending messages isn't available in this conversation: only the agent owner's own runs "
         "can prepare messages. Nothing was sent."),
        (403, {"detail": "building_mode"}, "Sending messages isn't available in building mode. Nothing was sent."),
        (400, {"detail": "reply_to_not_opened"},
         "reply_to must be the id of the message opened in this chat; omit it for a new message. "
         "Nothing was sent."),
        (404, {"detail": "reports/q3.pdf was not found in the workspace"},
         "reports/q3.pdf was not found in the workspace. Nothing was sent."),
        (400, {"detail": "Folders can't be attached: reports."}, "Folders can't be attached: reports. Nothing was sent."),
        (413, {"detail": "Each file can be at most 10 MiB."}, "Each file can be at most 10 MiB. Nothing was sent."),
        (502, "<html>bad gateway</html>", "The message service answered HTTP 502. Nothing was sent."),
    ],
)
def test_client_turns_refusals_into_failed_results(monkeypatch, status, body, expected):
    def respond(_request):
        if isinstance(body, dict):
            return httpx.Response(status, json=body)
        return httpx.Response(status, text=body)

    client, _seen = _client(monkeypatch, respond)
    text, is_error = client.call("messages_send", _ARGS, SESSION_ID)
    assert is_error is False
    assert json.loads(text) == {"status": "failed", "message": expected}


def test_client_without_a_session_fails_without_calling(monkeypatch):
    client, seen = _client(monkeypatch, lambda _r: httpx.Response(201, json={}))
    text, is_error = client.call("messages_send", _ARGS, None)
    assert is_error is False and json.loads(text)["status"] == "failed"
    assert seen == []


# ── Names, files, route model, prompt ────────────────────────────────────


def test_names_are_pre_approved_in_both_forms(schema):
    from core.server.adapters.tool_name_registry import (
        CINNA_MESSAGE_TOOLS,
        PRE_APPROVED_TOOLS,
    )

    from app.services.sessions.message_service import PRE_ALLOWED_TOOLS

    assert list(CINNA_MESSAGE_TOOLS) == list(schema["tools"])
    for name in schema["tools"]:
        for form in (f"mcp__cinna__{name}", f"cinna_{name}"):
            assert form in PRE_APPROVED_TOOLS
            assert form in PRE_ALLOWED_TOOLS


def test_opencode_adapter_advertises_and_records_the_flag():
    source = (_CORE_SERVER / "adapters" / "opencode_sdk_adapter.py").read_text(encoding="utf-8")
    assert "tools.extend(CINNA_MESSAGE_TOOL_NAMES_CLAUDE)" in source
    assert '"messages_send": verified.get("messages_send") is True' in source


def test_environment_receives_the_schema_byte_identical(tmp_path):
    from core.server.tools.cinna_messages_protocol import SCHEMA_RELATIVE_PATH

    from app.services.environments.platform_protocol_files import (
        PROTOCOL_FILES,
        install_platform_protocol,
    )

    assert SCHEMA_RELATIVE_PATH.as_posix() in PROTOCOL_FILES
    core = tmp_path / "app" / "core"
    install_platform_protocol(core, _TEMPLATES)
    assert (core / SCHEMA_RELATIVE_PATH).read_bytes() == _SCHEMA.read_bytes()


def test_backend_route_model_takes_the_tool_fields_plus_the_session(schema):
    from pydantic import ValidationError

    from app.models.messages.user_message_draft import AgentMessageDraftCreate

    tool_fields = set(_with_reply_to(schema)["properties"])
    assert set(AgentMessageDraftCreate.model_fields) == tool_fields | {"session_id"}
    with pytest.raises(ValidationError):
        AgentMessageDraftCreate(session_id=SESSION_ID, **_ARGS, extra="x")


def test_prompt_line_only_where_the_tool_is_offered(tmp_path):
    from core.server.prompt_generator import MESSAGES_SEND_PROMPT_LINE, PromptGenerator

    generator = PromptGenerator(str(tmp_path))
    with_flag = generator.generate_conversation_mode_prompt({"messages_send": True})
    without = generator.generate_conversation_mode_prompt({"messages_send": False})
    assert MESSAGES_SEND_PROMPT_LINE in with_flag
    assert "messages_send" not in without
    assert MESSAGES_SEND_PROMPT_LINE.startswith(
        "When the user explicitly asks you to send, share or forward something to a person, "
        "use Cinna's `messages_send` tool;"
    )
    assert MESSAGES_SEND_PROMPT_LINE.endswith("Never call it on your own initiative.")
