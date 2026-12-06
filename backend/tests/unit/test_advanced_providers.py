"""
Advanced-provider and cross-SDK tests.

Tests cover:
1. OpenCode adapter SUPPORTED_PROVIDERS list
2. Cross-SDK scenario: Claude Code (building) + OpenCode (conversation)
   — config generation produces per-mode directories with correct configs
3. OpenCode config structure validation (tools, MCP, permissions)

All filesystem writes use tmp_path fixtures so no real environment directories
are required. No Docker, no real API keys needed.
"""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_BACKEND_DIR = Path(__file__).parents[2]
_ADAPTER_DIR = (
    _BACKEND_DIR
    / "app"
    / "env-templates"
    / "app_core_base"
    / "core"
    / "server"
    / "adapters"
)


def _make_environment(
    sdk_building="claude-code/anthropic",
    sdk_conversation="opencode/openai",
    model_override_building=None,
    model_override_conversation=None,
    conversation_cred_id=None,
    building_cred_id=None,
):
    """Build a minimal mock AgentEnvironment suitable for lifecycle tests."""
    env = MagicMock()
    env.id = "test-env-id"
    env.agent_sdk_building = sdk_building
    env.agent_sdk_conversation = sdk_conversation
    env.model_override_building = model_override_building
    env.model_override_conversation = model_override_conversation
    env.conversation_ai_credential_id = conversation_cred_id
    env.building_ai_credential_id = building_cred_id
    return env


# ---------------------------------------------------------------------------
# 1. OpenCode adapter SUPPORTED_PROVIDERS
# ---------------------------------------------------------------------------

class TestOpenCodeAdapterSupportedProviders:
    """Verify the adapter's SUPPORTED_PROVIDERS list."""

    def test_core_providers_present(self):
        """SUPPORTED_PROVIDERS includes the currently implemented providers."""
        src = (_ADAPTER_DIR / "opencode_sdk_adapter.py").read_text()
        start_idx = src.find("SUPPORTED_PROVIDERS")
        if start_idx == -1:
            pytest.fail("SUPPORTED_PROVIDERS not found in opencode_sdk_adapter.py")
        block_end = src.find("]", start_idx)
        block = src[start_idx:block_end + 1]

        for provider in ("anthropic", "openai", "openai_compatible", "google"):
            assert provider in block, f"'{provider}' not in SUPPORTED_PROVIDERS"


# ---------------------------------------------------------------------------
# 2. Cross-SDK: Claude Code (building) + OpenCode (conversation)
# ---------------------------------------------------------------------------

class TestOpenAICompatibleModelId:
    """An openai_compatible model id is the endpoint's own and is kept whole."""

    def _config(self, tmp_path, model, provider="openai_compatible"):
        from app.services.environments.environment_lifecycle import EnvironmentLifecycleManager

        env = _make_environment(
            sdk_building=f"opencode/{provider}",
            sdk_conversation=f"opencode/{provider}",
            model_override_conversation=model,
        )
        kwargs = (
            {"openai_compatible_api_key": "sk-x", "openai_compatible_base_url": "http://endpoint/v1"}
            if provider == "openai_compatible" else {"openai_api_key": "sk-x"}
        )
        EnvironmentLifecycleManager()._generate_opencode_config_files(tmp_path, env, **kwargs)
        path = tmp_path / "app" / "core" / ".opencode" / "conversation" / "opencode.json"
        return json.loads(path.read_text())

    def test_slash_in_the_endpoint_model_id_is_kept(self, tmp_path):
        config = self._config(tmp_path, "openai/gpt-5.6-luna")

        assert config["model"] == "custom/openai/gpt-5.6-luna"
        models = config["providers"]["custom"]["models"]
        assert list(models) == ["openai/gpt-5.6-luna"]
        assert models["openai/gpt-5.6-luna"]["name"] == "openai/gpt-5.6-luna"

    def test_model_without_a_slash_is_unchanged(self, tmp_path):
        config = self._config(tmp_path, "granite4:latest")

        assert config["model"] == "custom/granite4:latest"
        assert list(config["providers"]["custom"]["models"]) == ["granite4:latest"]

    def test_builtin_provider_still_drops_its_prefix(self, tmp_path):
        config = self._config(tmp_path, "openai/gpt-4o-mini", provider="openai")

        assert config["model"] == "openai/gpt-4o-mini"
        assert list(config["providers"]["openai"]["models"]) == ["gpt-4o-mini"]


class TestCrossSDKConfigGeneration:
    """
    Config generation for cross-SDK setup:
    - Building: Claude Code (no opencode config generated)
    - Conversation: OpenCode + OpenAI
    """

    def test_conversation_config_generated(self, tmp_path):
        """Conversation opencode.json is generated for opencode/openai."""
        from app.services.environments.environment_lifecycle import EnvironmentLifecycleManager

        mgr = EnvironmentLifecycleManager()
        env = _make_environment(
            sdk_building="claude-code/anthropic",
            sdk_conversation="opencode/openai",
            model_override_conversation="openai/gpt-4o-mini",
        )

        mgr._generate_opencode_config_files(
            tmp_path,
            env,
            openai_api_key="sk-openai-test",
        )

        conv_config_path = tmp_path / "app" / "core" / ".opencode" / "conversation" / "opencode.json"
        assert conv_config_path.exists(), "conversation/opencode.json must be created"

        config = json.loads(conv_config_path.read_text())
        assert config["model"] == "openai/gpt-4o-mini"

    def test_no_building_config_for_claude_code(self, tmp_path):
        """Building config is NOT generated when building SDK is claude-code."""
        from app.services.environments.environment_lifecycle import EnvironmentLifecycleManager

        mgr = EnvironmentLifecycleManager()
        env = _make_environment(
            sdk_building="claude-code/anthropic",
            sdk_conversation="opencode/openai",
        )

        mgr._generate_opencode_config_files(
            tmp_path,
            env,
            openai_api_key="sk-openai-test",
        )

        building_config_path = tmp_path / "app" / "core" / ".opencode" / "building" / "opencode.json"
        assert not building_config_path.exists(), (
            "building/opencode.json must NOT be created when SDK is claude-code"
        )

    def test_both_modes_generated_for_opencode(self, tmp_path):
        """Both building and conversation configs generated when both use opencode."""
        from app.services.environments.environment_lifecycle import EnvironmentLifecycleManager

        mgr = EnvironmentLifecycleManager()
        env = _make_environment(
            sdk_building="opencode/anthropic",
            sdk_conversation="opencode/openai",
        )

        mgr._generate_opencode_config_files(
            tmp_path,
            env,
            anthropic_api_key="sk-ant-test",
            openai_api_key="sk-openai-test",
        )

        opencode_dir = tmp_path / "app" / "core" / ".opencode"
        assert (opencode_dir / "building" / "opencode.json").exists()
        assert (opencode_dir / "conversation" / "opencode.json").exists()


# ---------------------------------------------------------------------------
# 3. OpenCode config structure validation
# ---------------------------------------------------------------------------

class TestOpenCodeConfigStructure:
    """Verify structure of generated opencode.json config files."""

    @staticmethod
    def _generate(tmp_path):
        from app.services.environments.environment_lifecycle import EnvironmentLifecycleManager

        mgr = EnvironmentLifecycleManager()
        env = _make_environment(
            sdk_building="opencode/anthropic",
            sdk_conversation="opencode/anthropic",
        )
        mgr._generate_opencode_config_files(
            tmp_path, env, anthropic_api_key="sk-ant-test",
        )
        opencode_dir = tmp_path / "app" / "core" / ".opencode"
        return (
            json.loads((opencode_dir / "building" / "opencode.json").read_text()),
            json.loads((opencode_dir / "conversation" / "opencode.json").read_text()),
        )

    def test_config_is_native_opencode_2_shape(self, tmp_path):
        """OpenCode 2 config: no 1.x keys; built-ins come from the permission ruleset."""
        _, config = self._generate(tmp_path)

        for legacy_key in ("$schema", "tools", "server", "permission", "provider"):
            assert legacy_key not in config, legacy_key
        # Ordered ruleset, last match wins: the catch-all allow comes first.
        assert config["permissions"][0] == {"action": "*", "resource": "*", "effect": "allow"}
        assert config["providers"]["anthropic"]["settings"]["apiKey"] == "sk-ant-test"
        assert config["model"].startswith("anthropic/")
        assert config["plugins"] == ["-opencode.config.compatibility"]
        assert {"action": "provider.use", "resource": "opencode", "effect": "deny"} in config["policies"]
        assert config["update"] == "disable"
        assert config["skills"] == ["/root/.claude/skills"]

    def test_config_has_mcp_bridges(self, tmp_path):
        """MCP bridge servers live under `mcp.servers`, Code Mode off."""
        building_config, conv_config = self._generate(tmp_path)

        building = building_config["mcp"]["servers"]
        conversation = conv_config["mcp"]["servers"]
        assert set(building) == {"knowledge", "cinna"}, "the agent_task bridge was replaced by cinna"
        assert set(conversation) == {"cinna"}, "knowledge is building-only"
        for servers in (building, conversation):
            for name, entry in servers.items():
                assert entry["codemode"] is False, name
                assert entry["type"] == "local", name

    def test_modes_point_at_their_own_runtime_agents_md(self, tmp_path):
        """One `opencode acp` per mode (no ports): each reads its own AGENTS.md."""
        building_config, conv_config = self._generate(tmp_path)

        assert building_config["instructions"] == ["/tmp/.opencode_building/AGENTS.md"]
        assert conv_config["instructions"] == ["/tmp/.opencode_conversation/AGENTS.md"]

    def test_config_file_permissions(self, tmp_path):
        """Config files have restricted permissions (0600)."""
        from app.services.environments.environment_lifecycle import EnvironmentLifecycleManager
        import stat

        mgr = EnvironmentLifecycleManager()
        env = _make_environment(
            sdk_building="opencode/anthropic",
            sdk_conversation="opencode/anthropic",
        )

        mgr._generate_opencode_config_files(
            tmp_path, env, anthropic_api_key="sk-ant-test",
        )

        config_path = tmp_path / "app" / "core" / ".opencode" / "conversation" / "opencode.json"
        mode = config_path.stat().st_mode & 0o777
        assert mode == 0o600, f"Expected 0600 permissions, got {oct(mode)}"
