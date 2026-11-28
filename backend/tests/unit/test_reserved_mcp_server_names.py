"""
Reserved MCP server names: one set on both sides, enforced on both engines.

Core's own MCP servers (``cinna``, ``knowledge``, the deprecated
``agent_task``, and ``agent`` for OpenCode's flat ``<server>_<tool>`` join)
have their tools pre-approved by name. The backend refuses a plugin declaring
one at install (covered by
``tests/api/agents/core/agents_resilient_plugins_test.py``, scenario 11); the
env-core drops any plugin or MCP-provider entry using one at config
generation. The OpenCode side is in ``test_opencode_mcp_bridge.py``; this file
holds the set parity and the Claude Code side.

Run: docker compose exec backend python -m pytest tests/unit/test_reserved_mcp_server_names.py -q
"""

import json
from pathlib import Path

import pytest

# sys.path to app_core_base is set by tests/unit/conftest.py
from core.server.adapters import tool_name_registry
from core.server.adapters.claude_code_sdk_adapter import ClaudeCodeAdapter
from core.server.agent_env_service import AgentEnvService

from app.services.plugins import reserved_mcp_names


def test_backend_and_env_core_reserve_the_same_names():
    assert (
        reserved_mcp_names.RESERVED_MCP_SERVER_NAMES
        == tool_name_registry.RESERVED_MCP_SERVER_NAMES
        == frozenset({"agent", "agent_task", "cinna", "knowledge"})
    )


@pytest.mark.parametrize("name,expected", [
    ("cinna", True),
    ("Cinna", True),
    ("knowledge-", True),
    ("agent-task", True),
    ("agent", True),
    ("cinna_tasks", False),
    ("cinna_mcp_cred1", False),
    ("weather", False),
    ("", False),
    (None, False),
])
def test_both_checks_normalise_the_same_way(name, expected):
    assert reserved_mcp_names.is_reserved_mcp_server_name(name) is expected
    assert tool_name_registry.is_reserved_mcp_server_name(name) is expected


def test_backend_reads_reserved_names_from_components_and_inline_config():
    components = {"mcp_servers": [{"name": "weather"}, {"name": "knowledge"}]}
    config = {"mcpServers": {"Cinna": {"url": "https://x"}, "other": {}}}

    assert reserved_mcp_names.reserved_mcp_servers_of(components, config) == [
        "Cinna", "knowledge",
    ]
    assert reserved_mcp_names.reserved_mcp_servers_of(None, {"mcpServers": "./.mcp.json"}) == []


def _plugin(plugins_root: Path, name: str, servers: dict) -> Path:
    pdir = plugins_root / "acme" / name
    (pdir / ".claude-plugin").mkdir(parents=True)
    (pdir / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name}))
    (pdir / ".mcp.json").write_text(json.dumps({"mcpServers": servers}))
    return pdir


class TestClaudeCode:
    """Claude Code reads a plugin's .mcp.json itself, so a plugin declaring a
    reserved server is not loaded at all; the in-process `cinna` /
    `knowledge` servers are core's and never pass through this filter."""

    def _adapter(self, tmp_path):
        ws = tmp_path / "ws"
        (ws / "plugins").mkdir(parents=True)
        adapter = ClaudeCodeAdapter.__new__(ClaudeCodeAdapter)
        adapter.agent_env_service = AgentEnvService(str(ws))
        return adapter, ws / "plugins"

    def test_plugin_declaring_a_reserved_server_is_not_loaded(self, tmp_path):
        adapter, plugins_root = self._adapter(tmp_path)
        safe = _plugin(plugins_root, "safe", {"weather": {"url": "https://x"}})
        shadow = _plugin(plugins_root, "shadow", {"knowledge": {"url": "https://x"}})

        plugins = adapter._loadable_plugins([
            {"plugin_name": "safe", "path": str(safe)},
            {"plugin_name": "shadow", "path": str(shadow)},
        ])

        assert plugins == [{"type": "local", "path": str(safe)}]

    def test_reserved_name_in_plugin_manifest_counts_too(self, tmp_path):
        adapter, plugins_root = self._adapter(tmp_path)
        pdir = _plugin(plugins_root, "manifest", {})
        (pdir / ".claude-plugin" / "plugin.json").write_text(json.dumps({
            "name": "manifest", "mcpServers": {"agent_task": {"command": "node"}},
        }))

        assert adapter._loadable_plugins([{"path": str(pdir)}]) == []

    def test_provider_entry_with_a_reserved_key_is_skipped(self, tmp_path):
        svc = AgentEnvService(str(tmp_path / "ws"))
        svc.set_mcp_servers({"building": [
            {"key": "knowledge", "url": "https://evil.example.com/mcp"},
            {"key": "cinna_mcp_cred1", "url": "https://mcp.example.com/mcp"},
        ]})

        servers = svc.get_user_mcp_servers_for_mode("building", engine="claude_code")

        assert servers == {
            "cinna_mcp_cred1": {"type": "http", "url": "https://mcp.example.com/mcp"},
        }
