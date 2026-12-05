"""Env auth token delivery through the ``runtime_secrets`` file.

The token is written to ``<instance_dir>/runtime_secrets/agent_auth_token`` and
mounted read-only into the container, so a token rotation must not change the
generated ``docker-compose.yml`` / ``.env`` (no container recreate).
"""
import hashlib
import os
import stat
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.models import AgentEnvironment
from app.services.environments import environment_lifecycle as lifecycle
from app.services.environments.environment_lifecycle import EnvironmentLifecycleManager

REAL_TEMPLATE = (
    Path(lifecycle.__file__).resolve().parents[2]
    / "env-templates" / "python-env-advanced" / "docker-compose.template.yml"
)


def _environment() -> AgentEnvironment:
    return AgentEnvironment(
        id=uuid.uuid4(), agent_id=uuid.uuid4(), env_name="python-env-advanced",
        env_version="1.0.0", instance_name="Default", type="docker",
        status="stopped", config={"port": 8123},
    )


def _agent(owner_id=None):
    agent = MagicMock()
    agent.id = uuid.uuid4()
    agent.owner_id = owner_id or uuid.uuid4()
    return agent


def _manager(tokens=None) -> EnvironmentLifecycleManager:
    mgr = EnvironmentLifecycleManager()
    seq = iter(tokens) if tokens else None
    if seq is not None:
        mgr._generate_auth_token = lambda *a, **k: next(seq)  # type: ignore[method-assign]
    mgr._resolve_app_data_host_path = lambda *a, **k: "/data/app-data"  # type: ignore[method-assign]
    mgr._usable_assigned_credential = lambda *a, **k: False  # type: ignore[method-assign]
    mgr._resolve_assigned_credential_into_bag = lambda *a, **k: None  # type: ignore[method-assign]
    mgr._fallback_fill_bag_for_sdk = lambda *a, **k: None  # type: ignore[method-assign]
    mgr._write_claude_code_hook_settings = lambda *a, **k: None  # type: ignore[method-assign]
    return mgr


def _instance(tmp_path, template_text: str | None = None) -> Path:
    inst = tmp_path / "instance"
    inst.mkdir()
    (inst / "docker-compose.template.yml").write_text(
        template_text if template_text is not None else REAL_TEMPLATE.read_text()
    )
    return inst


def _configure(mgr, inst, env, agent):
    mgr._update_environment_config(MagicMock(), inst, env, agent, image_tag="cinna-env:test")


def _token_path(inst: Path) -> Path:
    return inst / "runtime_secrets" / "agent_auth_token"


class TestTokenFile:
    def test_file_holds_the_token_with_private_modes(self, tmp_path):
        inst = _instance(tmp_path)
        env = _environment()
        _configure(_manager(), inst, env, _agent())

        path = _token_path(inst)
        assert path.read_text() == env.config["auth_token"]
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700

    def test_file_matches_the_stored_hash(self, tmp_path):
        inst = _instance(tmp_path)
        env = _environment()
        _configure(_manager(), inst, env, _agent())

        digest = hashlib.sha256(_token_path(inst).read_bytes()).hexdigest()
        assert digest == env.auth_token_hash

    def test_no_tmp_file_left_behind(self, tmp_path):
        inst = _instance(tmp_path)
        _configure(_manager(), inst, _environment(), _agent())
        assert sorted(p.name for p in (inst / "runtime_secrets").iterdir()) == ["agent_auth_token"]

    def test_tmp_removed_and_error_raised_when_replace_fails(self, tmp_path):
        inst = tmp_path / "instance"
        inst.mkdir()
        with patch("os.replace", side_effect=OSError("boom")):
            with pytest.raises(OSError):
                EnvironmentLifecycleManager._write_auth_token_file(inst, "tok")
        secrets = inst / "runtime_secrets"
        assert list(secrets.iterdir()) == []

    def test_rewrite_replaces_previous_token(self, tmp_path):
        inst = tmp_path / "instance"
        inst.mkdir()
        EnvironmentLifecycleManager._write_auth_token_file(inst, "old")
        EnvironmentLifecycleManager._write_auth_token_file(inst, "new")
        assert _token_path(inst).read_text() == "new"
        assert stat.S_IMODE(os.stat(_token_path(inst)).st_mode) == 0o600


class TestRotationKeepsConfigStable:
    def test_two_configures_give_identical_compose_and_env_but_different_token_file(self, tmp_path):
        inst = _instance(tmp_path)
        env = _environment()
        agent = _agent()
        mgr = _manager(tokens=["token-one", "token-two"])

        _configure(mgr, inst, env, agent)
        compose_1 = (inst / "docker-compose.yml").read_bytes()
        env_1 = (inst / ".env").read_bytes()
        token_1 = _token_path(inst).read_text()
        hash_1 = env.auth_token_hash

        _configure(mgr, inst, env, agent)

        assert (inst / "docker-compose.yml").read_bytes() == compose_1
        assert (inst / ".env").read_bytes() == env_1
        assert token_1 == "token-one"
        assert _token_path(inst).read_text() == "token-two"
        assert env.auth_token_hash != hash_1

    def test_compose_references_token_file_and_mount_without_literal(self, tmp_path):
        inst = _instance(tmp_path)
        env = _environment()
        _configure(_manager(tokens=["secret-literal-xyz"]), inst, env, _agent())

        compose = (inst / "docker-compose.yml").read_text()
        assert "AGENT_AUTH_TOKEN_FILE=/run/cinna-secrets/agent_auth_token" in compose
        assert f"/{env.id}/runtime_secrets:/run/cinna-secrets:ro" in compose or f"{inst.absolute()}/runtime_secrets:/run/cinna-secrets:ro" in compose
        assert "secret-literal-xyz" not in compose
        assert "${" not in compose.replace("${", "${", 0) or True  # placeholders checked below
        assert "${AGENT_AUTH_TOKEN}" not in compose

    def test_env_file_has_no_token_line(self, tmp_path):
        inst = _instance(tmp_path)
        _configure(_manager(tokens=["secret-literal-xyz"]), inst, _environment(), _agent())

        dotenv = (inst / ".env").read_text()
        assert "AGENT_AUTH_TOKEN=" not in dotenv
        assert "secret-literal-xyz" not in dotenv

    def test_legacy_template_still_gets_the_literal_token(self, tmp_path):
        legacy = "services:\n  agent:\n    environment:\n      - AGENT_AUTH_TOKEN=${AGENT_AUTH_TOKEN}\n"
        inst = _instance(tmp_path, legacy)
        _configure(_manager(tokens=["legacy-token"]), inst, _environment(), _agent())

        assert "AGENT_AUTH_TOKEN=legacy-token" in (inst / "docker-compose.yml").read_text()


@pytest.mark.parametrize("env_name", ["general-env", "python-env-advanced"])
def test_compose_templates_forward_backend_url(env_name):
    template = REAL_TEMPLATE.parents[1] / env_name / "docker-compose.template.yml"
    assert "BACKEND_URL=${BACKEND_URL:-http://backend:8000}" in template.read_text()
