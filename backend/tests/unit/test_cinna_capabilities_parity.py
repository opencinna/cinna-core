"""
Cinna capabilities parity ratchet — the agent environment's ``capabilities_*``
tools equal ``capabilities.schema.json`` (capability discovery plan §2, §12).

Same arrangement as ``test_cinna_artifacts_parity.py``: the schema is authored
in ``docs/local_agent_kit/protocols/`` and synced into the platform-knowledge-env
kit snapshot, which is what environments receive and what these tests read.

Asserted here, against the schema read independently of the code under test:

* the schema's tool names == the env registry == the Claude Code binding ==
  the OpenCode bridge, and both engine forms are pre-approved (env registry and
  the backend's ``PRE_ALLOWED_TOOLS``);
* the mode -> toolset matrix: ``cinna_toolsets_for_mode`` gives building the
  capabilities toolset and conversation none; the bridge offers the tools only
  when ``CINNA_OPENCODE_MODE == "building"``;
* the backend's request models accept the schema's input fields (plus the
  host-added ``session_id``) and the refusal codes agree;
* the env client posts to ``/api/v1/agent/capabilities/<route>`` with the
  session id, and refuses locally without one.

The API-observable side (search, propose, refusals) is covered in
``tests/api/addons/capabilities_search_test.py`` and
``tests/api/addons/capability_proposals_test.py``.
"""
import asyncio
import importlib.util
import json
import sys
import types
import typing
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_BACKEND = Path(__file__).parents[2]
_TEMPLATES = _BACKEND / "app" / "env-templates"
_KIT_SNAPSHOT = _TEMPLATES / "platform-knowledge-env" / "app" / "workspace" / "knowledge" / "local-kit"
_SCHEMA = _KIT_SNAPSHOT / "protocols" / "capabilities.schema.json"
_TASKS_SCHEMA = _KIT_SNAPSHOT / "protocols" / "tasks.schema.json"
_ARTIFACTS_SCHEMA = _KIT_SNAPSHOT / "protocols" / "artifacts.schema.json"
_CORE_SERVER = _TEMPLATES / "app_core_base" / "core" / "server"
_BRIDGE = _CORE_SERVER / "tools" / "mcp_bridge" / "cinna_server.py"

EXPECTED_TOOLS = ["capabilities_search", "capabilities_propose"]


@pytest.fixture(scope="module")
def schema() -> dict:
    return json.loads(_SCHEMA.read_text(encoding="utf-8"))


def _tool_names(path: Path) -> list[str]:
    return list(json.loads(path.read_text(encoding="utf-8"))["tools"])


def _inlined(node, defs: dict):
    """The input schema with local ``#/$defs/...`` refs inlined, as hosts serve it."""
    if isinstance(node, dict):
        if set(node) == {"$ref"} and node["$ref"].startswith("#/$defs/"):
            return _inlined(defs[node["$ref"].removeprefix("#/$defs/")], defs)
        return {k: _inlined(v, defs) for k, v in node.items()}
    if isinstance(node, list):
        return [_inlined(v, defs) for v in node]
    return node


def _served_input(schema: dict, name: str) -> dict:
    return _inlined(schema["tools"][name]["inputSchema"], schema["$defs"])


# ── Schema and kit ───────────────────────────────────────────────────────


def test_schema_declares_the_cinna_server_and_two_tools(schema):
    assert schema["server"] == "cinna"
    assert schema["cinna_protocol"] == "capabilities/1"
    assert schema["protocol_version"] == 1
    assert list(schema["tools"]) == EXPECTED_TOOLS
    for spec in schema["tools"].values():
        assert spec["inputSchema"]["additionalProperties"] is False
    assert schema["tools"]["capabilities_search"]["inputSchema"]["required"] == ["q"]
    assert schema["tools"]["capabilities_propose"]["inputSchema"]["required"] == ["ref", "reason"]


def test_kit_json_names_the_protocol_and_environments_receive_it(tmp_path):
    from app.services.environments.platform_protocol_files import (
        PROTOCOL_FILES,
        install_platform_protocol,
    )

    kit = json.loads((_KIT_SNAPSHOT / "kit.json").read_text(encoding="utf-8"))
    assert kit["protocols"]["capabilities"] == "protocols/capabilities.schema.json"
    assert "protocols/capabilities.schema.json" in PROTOCOL_FILES

    core = tmp_path / "app" / "core"
    installed = install_platform_protocol(core, _TEMPLATES)
    assert "protocols/capabilities.schema.json" in installed
    assert (core / "protocols" / "capabilities.schema.json").read_bytes() == _SCHEMA.read_bytes()


# ── Names everywhere ─────────────────────────────────────────────────────


def test_registry_matches_the_schema_and_both_forms_are_pre_approved(schema):
    from core.server.adapters.tool_name_registry import (
        CINNA_CAPABILITY_TOOL_NAMES_CLAUDE,
        CINNA_CAPABILITY_TOOL_NAMES_OPENCODE,
        CINNA_CAPABILITY_TOOLS,
        PRE_APPROVED_TOOLS,
    )

    from app.services.sessions.message_service import PRE_ALLOWED_TOOLS

    assert list(CINNA_CAPABILITY_TOOLS) == list(schema["tools"])
    assert list(CINNA_CAPABILITY_TOOL_NAMES_CLAUDE) == [f"mcp__cinna__{n}" for n in schema["tools"]]
    assert list(CINNA_CAPABILITY_TOOL_NAMES_OPENCODE) == [f"cinna_{n}" for n in schema["tools"]]
    for name in schema["tools"]:
        for form in (f"mcp__cinna__{name}", f"cinna_{name}"):
            assert form in PRE_APPROVED_TOOLS
            assert form in PRE_ALLOWED_TOOLS


def test_opencode_advertises_the_tools_in_building_only():
    source = (_CORE_SERVER / "adapters" / "opencode_sdk_adapter.py").read_text(encoding="utf-8")
    assert (
        'if mode == "building" and capabilities_schema_path().is_file():\n'
        "            tools.extend(CINNA_CAPABILITY_TOOL_NAMES_CLAUDE)"
    ) in source


# ── Claude Code binding ──────────────────────────────────────────────────


@pytest.fixture()
def fake_claude_sdk(monkeypatch):
    registered: list[dict] = []
    servers: list[dict] = []

    def tool(name, description, input_schema, *args, **kwargs):
        def wrap(handler):
            entry = {"name": name, "description": description, "inputSchema": input_schema, "handler": handler}
            registered.append(entry)
            return entry
        return wrap

    def create_sdk_mcp_server(**kwargs):
        servers.append(kwargs)
        return kwargs

    module = types.ModuleType("claude_agent_sdk")
    module.tool = tool
    module.create_sdk_mcp_server = create_sdk_mcp_server
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", module)
    monkeypatch.delitem(sys.modules, "core.server.tools.cinna_tasks_claude", raising=False)
    return registered, servers


def test_claude_binding_registers_exactly_the_schema(fake_claude_sdk, schema):
    registered, servers = fake_claude_sdk
    from core.server.tools.cinna_tasks_claude import TOOLSETS, build_cinna_server

    assert "capabilities" in TOOLSETS
    _server, allowed = build_cinna_server(("capabilities",))

    assert [s["name"] for s in servers] == ["cinna"]
    assert [t["name"] for t in registered] == EXPECTED_TOOLS
    for entry in registered:
        spec = schema["tools"][entry["name"]]
        assert entry["description"] == spec["description"]
        assert entry["inputSchema"] == _served_input(schema, entry["name"])
    assert allowed == [f"mcp__cinna__{n}" for n in EXPECTED_TOOLS]


def test_claude_binding_skips_the_toolset_when_the_schema_is_missing(fake_claude_sdk, monkeypatch, tmp_path):
    registered, _servers = fake_claude_sdk
    monkeypatch.setenv("CINNA_CAPABILITIES_SCHEMA_PATH", str(tmp_path / "absent.schema.json"))
    from core.server.tools.cinna_tasks_claude import build_cinna_server

    _server, allowed = build_cinna_server(("artifacts", "capabilities"))

    assert [t["name"] for t in registered] == _tool_names(_ARTIFACTS_SCHEMA)
    assert not any("capabilities_" in name for name in allowed)


@pytest.fixture(scope="module")
def toolsets_for():
    source = (_CORE_SERVER / "adapters" / "claude_code_sdk_adapter.py").read_text(encoding="utf-8")
    namespace: dict = {}
    start = source.index("def cinna_toolsets_for_mode")
    end = source.index("\ndef ", start + 1)
    exec(source[start:end], namespace)  # noqa: S102 — a pure function lifted from the adapter
    return namespace["cinna_toolsets_for_mode"]


@pytest.mark.parametrize("has_agent_api", [False, True])
def test_building_mode_serves_capabilities_conversation_does_not(toolsets_for, has_agent_api):
    building = toolsets_for("building", has_agent_api=has_agent_api)
    assert "capabilities" in building
    assert building[:2] == ("artifacts", "capabilities")
    assert ("api_requests" in building) is has_agent_api
    for context in (None, {"dashboard_id": "11111111-2222-3333-4444-555555555555"}):
        assert "capabilities" not in toolsets_for("conversation", context, has_agent_api=has_agent_api)
    assert toolsets_for("other", None, has_agent_api=has_agent_api) == ()


# ── OpenCode bridge ──────────────────────────────────────────────────────


def _load_bridge():
    spec = importlib.util.spec_from_file_location("cinna_server_capabilities_under_test", _BRIDGE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _list_tools(server):
    import mcp.types as mcp_types

    handler = server.request_handlers[mcp_types.ListToolsRequest]
    return asyncio.run(handler(mcp_types.ListToolsRequest(method="tools/list"))).root.tools


@pytest.mark.parametrize(
    "mode, offered",
    [("building", True), ("conversation", False), (None, False), ("", False)],
)
def test_bridge_capabilities_offered_follows_the_mode(monkeypatch, mode, offered):
    if mode is None:
        monkeypatch.delenv("CINNA_OPENCODE_MODE", raising=False)
    else:
        monkeypatch.setenv("CINNA_OPENCODE_MODE", mode)
    bridge = _load_bridge()
    assert bridge._capabilities_offered() is offered
    names = [t.name for t in _list_tools(bridge.build_server())]
    assert bool(set(EXPECTED_TOOLS) & set(names)) is offered
    if offered:
        assert names[-2:] == EXPECTED_TOOLS


def test_bridge_lists_the_schema_specs_in_building(monkeypatch, schema):
    monkeypatch.setenv("CINNA_OPENCODE_MODE", "building")
    tools = {t.name: t for t in _list_tools(_load_bridge().build_server())}
    for name in EXPECTED_TOOLS:
        assert tools[name].description == schema["tools"][name]["description"]
        assert tools[name].inputSchema == _served_input(schema, name)


def test_bridge_routes_a_call_with_the_callers_backend_session(monkeypatch, tmp_path):
    import mcp.types as mcp_types

    monkeypatch.setenv("CINNA_OPENCODE_MODE", "building")
    bridge = _load_bridge()
    context = tmp_path / "session_context.json"
    context.write_text(json.dumps({"backend_session_id": "sess-1"}))
    monkeypatch.setattr(bridge, "SESSION_CONTEXT_PATH", context)

    body = {"status": "proposed", "proposal_id": "p1", "title": "odoo", "version": "0.1.0"}
    client = MagicMock()
    client.call_result.return_value = MagicMock(text=json.dumps(body), is_error=False, structured=body)
    server = bridge.build_server(capabilities_client=client)
    handler = server.request_handlers[mcp_types.CallToolRequest]
    arguments = {"ref": "core-marketplace:abc", "reason": "needs the ERP"}
    result = asyncio.run(handler(mcp_types.CallToolRequest(
        method="tools/call",
        params=mcp_types.CallToolRequestParams(name="capabilities_propose", arguments=arguments),
    ))).root

    client.call_result.assert_called_once_with("capabilities_propose", arguments, "sess-1")
    assert result.isError is False
    assert result.structuredContent == body
    assert json.loads(result.content[0].text) == body


def test_bridge_refuses_an_input_outside_the_schema(monkeypatch):
    import mcp.types as mcp_types

    monkeypatch.setenv("CINNA_OPENCODE_MODE", "building")
    client = MagicMock()
    server = _load_bridge().build_server(capabilities_client=client)
    handler = server.request_handlers[mcp_types.CallToolRequest]
    result = asyncio.run(handler(mcp_types.CallToolRequest(
        method="tools/call",
        params=mcp_types.CallToolRequestParams(
            name="capabilities_propose", arguments={"ref": "core-catalog:x", "reason": "r", "title": "spoof"}
        ),
    ))).root

    assert result.isError is True
    client.call_result.assert_not_called()


# ── Env client ───────────────────────────────────────────────────────────


def test_client_posts_to_the_mapped_route_with_the_session_id():
    from core.server.tools import cinna_capabilities_protocol as proto

    client = proto.CinnaCapabilitiesClient(
        backend_url="http://backend:8000", auth_token="tok", env_id="env-1",
        tool_names=frozenset(EXPECTED_TOOLS),
    )
    response = MagicMock(status_code=200)
    response.json.return_value = {"data": [], "count": 0}
    with patch("httpx.Client") as client_cls:
        post = client_cls.return_value.__enter__.return_value.post
        post.return_value = response
        result = client.call_result("capabilities_search", {"q": "odoo", "kinds": None}, "sess-9")

    assert result.is_error is False
    assert result.structured == {"data": [], "count": 0}
    assert post.call_args.args[0] == "http://backend:8000/api/v1/agent/capabilities/search"
    assert post.call_args.kwargs["json"] == {"q": "odoo", "session_id": "sess-9"}
    assert post.call_args.kwargs["headers"]["X-Agent-Env-Id"] == "env-1"
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer tok"


def test_client_without_a_session_returns_invalid_session_without_calling():
    from core.server.tools import cinna_capabilities_protocol as proto

    client = proto.CinnaCapabilitiesClient(
        backend_url="http://backend:8000", auth_token="tok", env_id="env-1",
        tool_names=frozenset(EXPECTED_TOOLS),
    )
    with patch("httpx.Client") as client_cls:
        result = client.call_result("capabilities_propose", {"ref": "a:b", "reason": "r"}, None)
    client_cls.assert_not_called()
    assert result.is_error is True
    assert result.structured["error"]["code"] == "invalid_session"


def test_client_maps_a_body_error_to_an_error_result():
    from core.server.tools import cinna_capabilities_protocol as proto

    client = proto.CinnaCapabilitiesClient(
        backend_url="http://backend:8000", auth_token="tok", env_id="env-1",
        tool_names=frozenset(EXPECTED_TOOLS),
    )
    error = {"error": {"code": "invalid_session", "message": "nope"}}
    refused = {"status": "refused", "proposal_id": "p", "refusal": {"code": "limit", "message": "m"}}
    response = MagicMock(status_code=200)
    with patch("httpx.Client") as client_cls:
        post = client_cls.return_value.__enter__.return_value.post
        post.return_value = response
        response.json.return_value = error
        failed = client.call_result("capabilities_propose", {"ref": "a:b", "reason": "r"}, "s")
        response.json.return_value = refused
        refusal = client.call_result("capabilities_propose", {"ref": "a:b", "reason": "r"}, "s")
    assert failed.is_error is True and failed.structured == error
    # A refusal is a normal result (isError false), plan §10.3.
    assert refusal.is_error is False and refusal.structured == refused


# ── Backend models agree with the schema ─────────────────────────────────


def test_backend_request_models_match_the_schema_inputs(schema):
    from app.models.addons.capabilities import (
        AgentCapabilityProposeRequest,
        AgentCapabilitySearchRequest,
        AgentCapabilityToolErrorBody,
        RefusalCode,
    )

    search = schema["tools"]["capabilities_search"]["inputSchema"]["properties"]
    propose = schema["tools"]["capabilities_propose"]["inputSchema"]["properties"]
    assert set(AgentCapabilitySearchRequest.model_fields) == set(search) | {"session_id"}
    assert set(AgentCapabilityProposeRequest.model_fields) == set(propose) | {"session_id"}

    refusal_codes = {k for k in schema["refusals"] if k != "description"}
    assert refusal_codes == set(typing.get_args(RefusalCode))
    error_codes = {k for k in schema["errors"] if k != "description"}
    assert error_codes == set(typing.get_args(AgentCapabilityToolErrorBody.model_fields["code"].annotation))
