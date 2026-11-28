"""
Unit tests for the per-turn usage metadata (plan §5, E6).

``adapters/usage_metadata.py`` builds the one metadata shape every DONE, ERROR
and INTERRUPTED event of both adapters carries; ``opencode_sdk_adapter._turn_cost``
turns OpenCode's cumulative ``usage_update.cost.amount`` into a per-turn cost.

The adapters' use of these helpers is covered in
``test_claude_code_event_transformer.py`` (Claude Code) and
``test_opencode_acp_client.py`` (OpenCode over a fake ``opencode acp``); the
backend's storage of the keys in ``test_message_usage_metadata.py``.

Run: docker compose exec backend python -m pytest tests/unit/test_turn_usage_metadata.py -q
"""

import pytest

# sys.path to app_core_base is set by tests/unit/conftest.py
from core.server.adapters.opencode_sdk_adapter import _turn_cost, reported_model
from core.server.adapters.usage_metadata import (
    ENGINE_CLAUDE_CODE,
    ENGINE_OPENCODE,
    TURN_METADATA_KEYS,
    add_usage,
    build_turn_metadata,
    claude_model_from_usage,
    empty_usage,
    usage_from_acp,
    usage_from_claude,
)

NO_USAGE = {"input": None, "output": None, "cache_read": None, "cache_write": None, "reasoning": None}


class TestBuildTurnMetadata:
    def test_every_key_is_present_and_unknown_by_default(self):
        meta = build_turn_metadata(engine=ENGINE_OPENCODE)

        assert tuple(meta) == TURN_METADATA_KEYS
        assert meta == {
            "usage": NO_USAGE,
            "cost_usd": None,
            "cost_source": None,
            "model": None,
            "engine": "opencode",
            "engine_version": None,
            "image_version": None,
            "duration_ms": None,
            "num_turns": None,
        }

    def test_full_claude_code_turn(self):
        meta = build_turn_metadata(
            engine=ENGINE_CLAUDE_CODE,
            usage={"input": 10, "output": 20, "cache_read": 30, "cache_write": 40, "reasoning": None},
            cost_usd=0.0123,
            model="claude-haiku-5-5",
            engine_version="2.1.318",
            image_version="2.0.0",
            duration_ms=1500,
            num_turns=3,
        )

        assert meta == {
            "usage": {"input": 10, "output": 20, "cache_read": 30, "cache_write": 40, "reasoning": None},
            "cost_usd": 0.0123,
            "cost_source": "reported",
            "model": "claude-haiku-5-5",
            "engine": "claude-code",
            "engine_version": "2.1.318",
            "image_version": "2.0.0",
            "duration_ms": 1500,
            "num_turns": 3,
        }

    def test_cost_source_follows_cost(self):
        assert build_turn_metadata(engine=ENGINE_OPENCODE, cost_usd=0)["cost_source"] == "reported"
        assert build_turn_metadata(engine=ENGINE_OPENCODE, cost_usd=None)["cost_source"] is None

    @pytest.mark.parametrize("bad", [True, "0.1", [1]])
    def test_non_numeric_cost_is_unknown(self, bad):
        meta = build_turn_metadata(engine=ENGINE_OPENCODE, cost_usd=bad)

        assert meta["cost_usd"] is None
        assert meta["cost_source"] is None

    def test_non_integer_counts_are_unknown(self):
        meta = build_turn_metadata(
            engine=ENGINE_OPENCODE,
            usage={"input": 5.0, "output": "7", "cache_read": True, "cache_write": 1.5},
            duration_ms=12.0,
            num_turns="2",
        )

        assert meta["usage"] == {"input": 5, "output": None, "cache_read": None, "cache_write": None, "reasoning": None}
        assert meta["duration_ms"] == 12
        assert meta["num_turns"] is None

    def test_empty_strings_become_null(self):
        meta = build_turn_metadata(engine=ENGINE_OPENCODE, model="", engine_version="", image_version="")

        assert (meta["model"], meta["engine_version"], meta["image_version"]) == (None, None, None)


class TestClaudeReaders:
    def test_usage_from_result_message(self):
        usage = usage_from_claude({
            "input_tokens": 3, "output_tokens": 400,
            "cache_read_input_tokens": 12000, "cache_creation_input_tokens": 900,
            "server_tool_use": {"web_search_requests": 0},
        })

        assert usage == {"input": 3, "output": 400, "cache_read": 12000, "cache_write": 900, "reasoning": None}

    def test_missing_usage_is_all_unknown(self):
        assert usage_from_claude(None) == NO_USAGE
        assert empty_usage() == NO_USAGE

    def test_model_is_the_entry_with_most_output(self):
        model_usage = {
            "claude-haiku-5-5": {"inputTokens": 900, "outputTokens": 20},
            "claude-sonnet-5": {"inputTokens": 10, "outputTokens": 300},
        }

        assert claude_model_from_usage(model_usage) == "claude-sonnet-5"

    def test_no_model_usage_means_no_model(self):
        assert claude_model_from_usage(None) is None
        assert claude_model_from_usage({}) is None


class TestAcpReaders:
    def test_usage_from_prompt_answer(self):
        usage = usage_from_acp({
            "inputTokens": 100, "outputTokens": 50, "totalTokens": 170,
            "cachedReadTokens": 20, "cachedWriteTokens": 4, "thoughtTokens": 9,
        })

        assert usage == {"input": 100, "output": 50, "cache_read": 20, "cache_write": 4, "reasoning": 9}

    def test_unreported_cache_keys_are_zero_and_reasoning_null(self):
        usage = usage_from_acp({"inputTokens": 100, "outputTokens": 50, "totalTokens": 150})

        assert usage == {"input": 100, "output": 50, "cache_read": 0, "cache_write": 0, "reasoning": None}

    def test_no_usage_object_is_all_unknown(self):
        """A mid-stream cancel answers without usage."""
        assert usage_from_acp(None) == NO_USAGE

    def test_add_usage_sums_prompts_of_one_turn(self):
        first = {"input": 10, "output": 5, "cache_read": 0, "cache_write": 0, "reasoning": None}
        second = {"input": 7, "output": None, "cache_read": 3, "cache_write": 0, "reasoning": None}

        assert add_usage(first, second) == {"input": 17, "output": 5, "cache_read": 3, "cache_write": 0, "reasoning": None}
        assert add_usage(None, second) == second
        assert add_usage(first, None) == first
        assert add_usage(None, None) is None


class TestOpenCodeTurnCost:
    def test_growth_since_the_last_reading(self):
        assert _turn_cost(0.10, 0.25) == pytest.approx(0.15)

    def test_first_turn_of_a_new_session_starts_at_zero(self):
        assert _turn_cost(0.0, 0.02) == pytest.approx(0.02)

    def test_first_reading_of_a_loaded_session_in_a_new_process_is_unknown(self):
        assert _turn_cost(None, 7.5) is None

    @pytest.mark.parametrize("baseline,current", [
        (0.5, 0.0),   # amount 0
        (0.5, 0.4),   # fell (another process's reading)
        (0.5, 0.5),   # did not move
        (0.5, None),  # no reading at all
    ])
    def test_unknown_rather_than_free(self, baseline, current):
        assert _turn_cost(baseline, current) is None


def _generated_config(tmp_path, sdk: str, **keys) -> dict:
    """The conversation-mode opencode.json the backend writes for ``sdk``."""
    import json
    import uuid

    from app.models import AgentEnvironment
    from app.services.environments.environment_lifecycle import EnvironmentLifecycleManager

    environment = AgentEnvironment(id=uuid.uuid4(), agent_sdk_building=sdk, agent_sdk_conversation=sdk)
    EnvironmentLifecycleManager()._generate_opencode_config_files(tmp_path, environment, **keys)
    path = tmp_path / "app" / "core" / ".opencode" / "conversation" / "opencode.json"
    return json.loads(path.read_text())


class TestOpenCodeReportedModel:
    """E6 ``model`` names the model selected for the agent, never core's ``custom`` key."""

    def test_openai_compatible_reports_the_selected_model(self, tmp_path):
        config = _generated_config(
            tmp_path, "opencode/openai_compatible",
            openai_compatible_api_key="k", openai_compatible_base_url="https://gw.example/v1",
            openai_compatible_model="openai/gpt-5.6-luna",
        )

        assert config["model"] == "custom/openai/gpt-5.6-luna", "core's key plus the full endpoint id"
        assert "openai/gpt-5.6-luna" in config["providers"]["custom"]["models"]
        assert reported_model(config) == "openai/gpt-5.6-luna"

    def test_openai_compatible_bare_model(self, tmp_path):
        config = _generated_config(
            tmp_path, "opencode/openai_compatible",
            openai_compatible_api_key="k", openai_compatible_base_url="https://gw.example/v1",
            openai_compatible_model="granite4:latest",
        )

        assert reported_model(config) == "granite4:latest"

    def test_openai_reports_the_config_model(self, tmp_path):
        config = _generated_config(tmp_path, "opencode/openai", openai_api_key="k")

        assert reported_model(config) == config["model"]
        assert config["model"].startswith("openai/")

    def test_anthropic_reports_the_config_model(self, tmp_path):
        config = _generated_config(tmp_path, "opencode/anthropic", anthropic_api_key="k")

        assert reported_model(config) == config["model"]
        assert config["model"].startswith("anthropic/")

    def test_custom_config_without_a_name_falls_back_to_the_bare_id(self):
        # A config written before the backend kept the selected id as `name`.
        assert reported_model({"model": "custom/gpt-5.6-luna", "providers": {"custom": {}}}) == "gpt-5.6-luna"

    def test_no_model(self):
        assert reported_model({}) is None
