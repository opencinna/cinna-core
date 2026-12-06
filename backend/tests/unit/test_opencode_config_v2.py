"""
Unit tests for the OpenCode 2 native config the adapter runs with.

The backend writes native 2.x ``opencode.json`` per mode
(``EnvironmentLifecycleManager._generate_opencode_config_files``, covered in
``test_advanced_providers.py::TestOpenCodeConfigStructure`` and
``test_skills_engine_enablement.py::TestGeneratedOpenCodeConfigAllowsSkill``).
The adapter's ``_native_config`` is idempotent on that and also upgrades a
config still written for 1.x (an environment whose config was not
regenerated), so the engine never runs with the compatibility plugin, Zen
models or Code Mode on.

Run: docker compose exec backend python -m pytest tests/unit/test_opencode_config_v2.py -q
"""

import json

import pytest

# sys.path to app_core_base is set by tests/unit/conftest.py
from core.server.adapters.base import SDKConfig
from core.server.adapters.opencode_sdk_adapter import (
    OpenCodeAdapter,
    _legacy_permissions,
    _native_config,
    configured_model,
    native_mcp_server,
)

SKILLS_ROOT = "/root/.claude/skills"
COMPAT_OFF = "-opencode.config.compatibility"
ZEN_DENY = {"action": "provider.use", "resource": "opencode", "effect": "deny"}


def _backend_config(tmp_path, sdk="opencode/anthropic", mode="conversation") -> dict:
    from app.models import AgentEnvironment
    from app.services.environments.environment_lifecycle import EnvironmentLifecycleManager

    import uuid
    environment = AgentEnvironment(id=uuid.uuid4(), agent_sdk_building=sdk, agent_sdk_conversation=sdk)
    EnvironmentLifecycleManager()._generate_opencode_config_files(tmp_path, environment, anthropic_api_key="sk-test")
    return json.loads((tmp_path / "app" / "core" / ".opencode" / mode / "opencode.json").read_text())


class TestNativeShape:
    def test_knowledge_bridge_is_configured_in_building_mode_only(self, tmp_path):
        """Capability discovery §2 matrix: OpenCode conversation has no knowledge server."""
        building = _backend_config(tmp_path, mode="building")["mcp"]["servers"]
        conversation = _backend_config(tmp_path, mode="conversation")["mcp"]["servers"]

        assert {"knowledge", "cinna"} <= set(building)
        assert building["knowledge"]["command"][-1].endswith("mcp_bridge/knowledge_server.py")
        assert "knowledge" not in conversation
        assert "cinna" in conversation

    def test_backend_config_is_already_native(self, tmp_path):
        config = _backend_config(tmp_path)

        assert _native_config(config) == config

    def test_native_config_is_idempotent(self):
        once = _native_config({"model": "openai/gpt-x", "permission": {"*": "allow"}})

        assert _native_config(once) == once

    def test_an_empty_config_gets_every_safety_entry(self):
        config = _native_config({})

        assert config == {
            "mcp": {"servers": {}},
            "skills": [SKILLS_ROOT],
            "plugins": [COMPAT_OFF],
            "policies": [ZEN_DENY],
            "update": "disable",
        }

    def test_1x_config_is_upgraded(self):
        legacy = {
            "$schema": "https://opencode.ai/config.json",
            "model": "custom/granite",
            "server": {"port": 4097},
            "tools": {"bash": True},
            "permission": {"*": "allow", "skill": "allow"},
            "provider": {"custom": {"npm": "@ai-sdk/openai-compatible", "options": {"baseURL": "http://x"}, "models": {}}},
            "mcp": {"knowledge": {"type": "local", "command": ["python3", "k.py"], "enabled": True}},
            "skills": {"paths": ["/opt/skills"]},
            "plugin": ["my-plugin"],
            "disabled_providers": ["opencode"],
        }

        config = _native_config(legacy)

        for gone in ("$schema", "server", "tools", "permission", "provider", "plugin", "disabled_providers"):
            assert gone not in config, gone
        assert config["permissions"] == [
            {"action": "*", "resource": "*", "effect": "allow"},
            {"action": "skill", "resource": "*", "effect": "allow"},
        ]
        assert config["providers"] == {"custom": {
            "package": "@ai-sdk/openai-compatible", "settings": {"baseURL": "http://x"}, "models": {},
        }}
        assert config["mcp"] == {"servers": {"knowledge": {
            "type": "local", "command": ["python3", "k.py"], "disabled": False, "codemode": False,
        }}}
        assert config["skills"] == [SKILLS_ROOT, "/opt/skills"]
        assert config["plugins"] == [COMPAT_OFF, "my-plugin"]
        assert config["policies"] == [ZEN_DENY]
        assert config["model"] == "custom/granite"

    def test_existing_native_keys_win_over_legacy_ones(self):
        config = _native_config({
            "permissions": [{"action": "*", "resource": "*", "effect": "ask"}],
            "permission": {"*": "allow"},
            "providers": {"anthropic": {"settings": {"apiKey": "new"}}},
            "provider": {"anthropic": {"options": {"apiKey": "old"}}},
        })

        assert config["permissions"] == [{"action": "*", "resource": "*", "effect": "ask"}]
        assert config["providers"]["anthropic"] == {"settings": {"apiKey": "new"}}

    def test_update_setting_is_kept_when_present(self):
        assert _native_config({"update": "notify"})["update"] == "notify"


class TestPermissionTranslation:
    @pytest.mark.parametrize("legacy,action", [
        ("bash", "shell"),
        ("write", "edit"),
        ("patch", "edit"),
        ("task", "subagent"),
        ("edit", "edit"),
        ("skill", "skill"),
        ("webfetch", "webfetch"),
    ])
    def test_names_map_to_2x_actions(self, legacy, action):
        assert _legacy_permissions({legacy: "deny"}) == [{"action": action, "resource": "*", "effect": "deny"}]

    def test_catch_all_comes_first_whatever_its_position(self):
        rules = _legacy_permissions({"bash": "ask", "*": "allow"})

        assert rules == [
            {"action": "*", "resource": "*", "effect": "allow"},
            {"action": "shell", "resource": "*", "effect": "ask"},
        ]

    def test_per_resource_rules(self):
        rules = _legacy_permissions({"external_directory": {"/app/**": "allow", "/etc/**": "deny"}})

        assert rules == [
            {"action": "external_directory", "resource": "/app/**", "effect": "allow"},
            {"action": "external_directory", "resource": "/etc/**", "effect": "deny"},
        ]

    def test_a_bare_string_is_a_catch_all(self):
        assert _legacy_permissions("allow") == [{"action": "*", "resource": "*", "effect": "allow"}]

    def test_garbage_is_no_rules(self):
        assert _legacy_permissions(None) == []
        assert _legacy_permissions({"bash": 3}) == []


class TestMcpServers:
    def test_code_mode_is_off_and_enabled_becomes_disabled(self):
        assert native_mcp_server({"type": "local", "command": ["x"], "enabled": False}) == {
            "type": "local", "command": ["x"], "disabled": True, "codemode": False,
        }

    def test_native_entry_keeps_its_keys(self):
        entry = {"type": "remote", "url": "https://mcp.example.com", "codemode": True, "disabled": False}

        assert native_mcp_server(entry) == {**entry, "codemode": False}
        assert entry["codemode"] is True, "the input entry is not mutated"


class TestConfiguredModel:
    @pytest.mark.parametrize("config,expected", [
        ({"model": "openai/gpt-5.6-luna"}, "openai/gpt-5.6-luna"),
        ({"model": {"providerID": "anthropic", "model": "claude-x"}}, "anthropic/claude-x"),
        ({"model": {"providerID": "anthropic"}}, None),
        ({"model": ""}, None),
        ({}, None),
    ])
    def test_model_as_provider_slash_model(self, config, expected):
        assert configured_model(config) == expected


class TestPluginMerge:
    def test_plugin_and_provider_servers_merge_with_code_mode_off(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        adapter = OpenCodeAdapter(SDKConfig(
            adapter_id="opencode/anthropic", adapter_type="opencode",
            provider="anthropic", workspace_dir=str(workspace),
        ))
        adapter._mode = "conversation"
        adapter._runtime_dir = tmp_path / "runtime"
        adapter._runtime_dir.mkdir()
        adapter.agent_env_service.get_opencode_plugin_artifacts = lambda mode: {
            "mcp_servers": {"plugin_acme_tool_weather": {"type": "local", "command": ["node"], "enabled": True}},
            "command_files": [],
            "skill_dirs": [str(tmp_path / "plugin_skills")],
            "unsupported": [],
        }
        adapter.agent_env_service.get_user_mcp_servers_for_mode = lambda mode, engine: {
            "cinna_mcp_cred1": {"type": "remote", "url": "https://mcp.example.com/mcp"},
        }
        mode_config = tmp_path / "mode_config"
        mode_config.mkdir()
        (mode_config / "opencode.json").write_text(json.dumps(_backend_config(tmp_path / "backend")))

        adapter._materialize_opencode_config(mode_config)

        runtime = json.loads((adapter._runtime_dir / "opencode.json").read_text())
        servers = runtime["mcp"]["servers"]
        # Knowledge is a building-mode toolset (capability discovery §2 matrix).
        assert set(servers) == {"cinna", "plugin_acme_tool_weather", "cinna_mcp_cred1"}
        assert all(entry["codemode"] is False for entry in servers.values())
        assert servers["plugin_acme_tool_weather"]["disabled"] is False
        assert runtime["skills"] == [SKILLS_ROOT, str(tmp_path / "plugin_skills")]
        assert runtime["plugins"][0] == COMPAT_OFF
        assert adapter._configured_model == runtime["model"]
        assert adapter._active_plugin_mcp_keys() == ["plugin_acme_tool_weather"]
        assert (adapter._runtime_dir / "opencode.json").stat().st_mode & 0o777 == 0o600
