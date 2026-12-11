"""The container keeps the user's tool approvals across a plugin install.

A manifest whose ``allowed_tools`` is absent or null comes from a core that
says nothing about approvals; a list, including an empty one, replaces what
the environment holds. The core half (the manifest always carries the list) is
in ``tests/api/agents/core/agents_resilient_plugins_test.py``.
"""
import json
from pathlib import Path

import pytest

from core.server.agent_env_service import AgentEnvService

TOOL = "mcp__plugin_acme_jira__createissue"


def _install(tmp_path: Path, manifest: dict, existing: str | None) -> tuple[dict, dict, AgentEnvService]:
    service = AgentEnvService(str(tmp_path / "ws"))
    service.plugins_dir.mkdir(parents=True)
    settings = service.plugins_dir / "settings.json"
    if existing is not None:
        settings.write_text(existing)
    service.install_plugins(manifest)
    return (
        json.loads(settings.read_text()),
        json.loads((service.plugins_dir / "manifest.json").read_text()),
        service,
    )


@pytest.mark.parametrize("manifest", [
    {"plugins": []},
    {"plugins": [], "allowed_tools": None},
])
def test_a_silent_manifest_keeps_the_approvals(tmp_path, manifest):
    existing = json.dumps({"active_plugins": [], "allowed_tools": [TOOL]})
    settings, stored, service = _install(tmp_path, manifest, existing)
    assert settings["allowed_tools"] == [TOOL]
    assert stored["allowed_tools"] == [TOOL]
    assert service.get_allowed_tools() == [TOOL]


@pytest.mark.parametrize("new", [[], ["mcp__other__tool"]])
def test_a_list_replaces_the_approvals(tmp_path, new):
    existing = json.dumps({"active_plugins": [], "allowed_tools": [TOOL]})
    settings, stored, _ = _install(
        tmp_path, {"plugins": [], "allowed_tools": new}, existing
    )
    assert settings["allowed_tools"] == new
    assert stored["allowed_tools"] == new


@pytest.mark.parametrize("existing", [
    None, "", "{not json", "[]", "null", '"x"', "{}",
    '{"allowed_tools": null}', '{"allowed_tools": "bash"}', '{"allowed_tools": {"a": 1}}',
])
def test_nothing_usable_to_keep_is_not_an_error(tmp_path, existing):
    settings, stored, service = _install(tmp_path, {"plugins": []}, existing)
    assert "allowed_tools" not in settings
    assert stored["allowed_tools"] is None
    assert service.get_allowed_tools() == []


def test_an_empty_list_already_there_stays_a_list(tmp_path):
    settings, _, _ = _install(tmp_path, {"plugins": []}, '{"allowed_tools": []}')
    assert settings["allowed_tools"] == []
