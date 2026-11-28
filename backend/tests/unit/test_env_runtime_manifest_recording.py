"""
Unit tests: what a running env runs is recorded on the AgentEnvironment row
(core-engine-upgrade plan §3.4).

``EnvironmentLifecycleManager._record_runtime_manifest`` reads env-core
``GET /runtime/manifest`` through the adapter after a successful bring-up in
``start_environment``, ``activate_suspended_environment`` and
``rebuild_environment`` (only when the container is running again). Engine
versions come from ``live``, falling back to ``manifest``; ``image_version``
from ``manifest`` only; values are trimmed to 32 characters. A failed read
(an old core without the route, an unreachable container) leaves the stored
values alone and never fails the bring-up.

MagicMock-driven: the database session is a MagicMock, the heavy lifecycle
steps are AsyncMocks and the adapter is ``tests/stubs/environment_adapter_stub``.
The API-observable result (the admin list's version columns) is covered in
``tests/api/agent_environments/admin_environments_test.py``.

Run: docker compose exec backend python -m pytest tests/unit/test_env_runtime_manifest_recording.py -q
"""

import asyncio
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models import AgentEnvironment
from app.services.environments.environment_lifecycle import EnvironmentLifecycleManager
from app.services.environments.template_image_service import template_image_service
from tests.stubs.environment_adapter_stub import EnvironmentTestAdapter

TAG = "cinna-env-general-env:abcdef123456"

MANIFEST_2_0 = {
    "manifest": {
        "schema": 1, "template": "general-env", "image_version": "2.0.0",
        "opencode": "2.2.5", "claude_code_cli": "2.1.318", "claude_agent_sdk": "0.2.178",
    },
    "live": {"opencode": "2.2.5", "claude_code_cli": "2.1.318", "claude_agent_sdk": "0.2.178"},
}


def _environment(**overrides) -> AgentEnvironment:
    values = dict(
        id=uuid.uuid4(), agent_id=uuid.uuid4(), env_name="general-env",
        instance_name="Default", type="docker", status="stopped", config={},
        current_image_tag=TAG,
    )
    values.update(overrides)
    return AgentEnvironment(**values)


def _manager(tmp_path, adapter) -> EnvironmentLifecycleManager:
    mgr = EnvironmentLifecycleManager()
    mgr.instances_dir = tmp_path / "instances"
    mgr.templates_dir = tmp_path / "templates"
    (mgr.templates_dir / "app_core_base" / "core").mkdir(parents=True)
    mgr.get_adapter = lambda environment: adapter  # type: ignore[method-assign]

    def _stamp(db, instance_dir, environment, agent, image_tag=None):
        environment.current_image_tag = image_tag

    mgr._container_exists = AsyncMock(return_value=True)  # type: ignore[method-assign]
    mgr._overwrite_infra_files = AsyncMock()  # type: ignore[method-assign]
    mgr._update_environment_config = MagicMock(side_effect=_stamp)  # type: ignore[method-assign]
    mgr._replace_core = AsyncMock()  # type: ignore[method-assign]
    mgr._setup_new_container = AsyncMock()  # type: ignore[method-assign]
    mgr._sync_dynamic_data = AsyncMock()  # type: ignore[method-assign]
    mgr._clear_critical_state = AsyncMock()  # type: ignore[method-assign]
    mgr.stop_environment = AsyncMock(return_value=True)  # type: ignore[method-assign]
    return mgr


@contextmanager
def _lifecycle_io():
    with (
        patch.object(template_image_service, "ensure_template_image", AsyncMock(return_value=TAG)),
        patch("app.services.events.event_service.event_service.emit_event", AsyncMock()),
    ):
        yield


def _agent():
    agent = MagicMock()
    agent.id, agent.owner_id = uuid.uuid4(), uuid.uuid4()
    return agent


def _versions(env: AgentEnvironment) -> tuple:
    return (env.image_version, env.opencode_version, env.claude_code_version, env.claude_agent_sdk_version)


# ===========================================================================
# What is recorded
# ===========================================================================

class TestRecordRuntimeManifest:
    def test_values_from_live_falling_back_to_manifest(self, tmp_path):
        adapter = EnvironmentTestAdapter()
        adapter.runtime_manifest = {
            "manifest": {"image_version": "2.0.0", "opencode": "2.2.5", "claude_code_cli": "2.1.318",
                         "claude_agent_sdk": "0.2.178"},
            # The binary on PATH wins over what the image was built with.
            "live": {"opencode": "2.2.6", "claude_code_cli": None, "claude_agent_sdk": ""},
        }
        env, db = _environment(), MagicMock()

        recorded = asyncio.run(_manager(tmp_path, adapter)._record_runtime_manifest(db, env))

        assert recorded is True
        assert _versions(env) == ("2.0.0", "2.2.6", "2.1.318", "0.2.178")
        assert env.runtime_manifest == adapter.runtime_manifest
        assert isinstance(env.runtime_manifest_at, datetime)
        db.commit.assert_called()

    def test_image_version_comes_from_the_manifest_only(self, tmp_path):
        """An image built before versioning has no manifest file: NULL, not invented."""
        adapter = EnvironmentTestAdapter()
        adapter.runtime_manifest = {
            "manifest": None,
            "live": {"opencode": "1.19.3", "claude_code_cli": "2.0.72", "claude_agent_sdk": "0.1.18",
                     "image_version": "9.9.9"},
        }
        env = _environment()

        asyncio.run(_manager(tmp_path, adapter)._record_runtime_manifest(MagicMock(), env))

        assert _versions(env) == (None, "1.19.3", "2.0.72", "0.1.18")

    def test_values_are_trimmed_to_32_characters(self, tmp_path):
        adapter = EnvironmentTestAdapter()
        adapter.runtime_manifest = {
            "manifest": {"image_version": "  2.0.0  "},
            "live": {"opencode": "2.2.5-" + "x" * 60, "claude_code_cli": None, "claude_agent_sdk": None},
        }
        env = _environment()

        asyncio.run(_manager(tmp_path, adapter)._record_runtime_manifest(MagicMock(), env))

        assert env.image_version == "2.0.0"
        assert env.opencode_version == ("2.2.5-" + "x" * 60)[:32]
        assert len(env.opencode_version) == 32

    @pytest.mark.parametrize("make_failure", [
        lambda adapter: adapter.unsupported_endpoints.add("/runtime/manifest"),  # old core: 404
        lambda adapter: setattr(adapter, "get_runtime_manifest", AsyncMock(side_effect=Exception("connection refused"))),
    ])
    def test_a_failed_read_keeps_the_stored_values(self, tmp_path, make_failure):
        adapter = EnvironmentTestAdapter()
        make_failure(adapter)
        stamped_at = datetime(2026, 11, 1, tzinfo=UTC)
        env = _environment(
            image_version="2.0.0", opencode_version="2.2.5", claude_code_version="2.1.318",
            claude_agent_sdk_version="0.2.178", runtime_manifest=MANIFEST_2_0, runtime_manifest_at=stamped_at,
        )
        db = MagicMock()

        recorded = asyncio.run(_manager(tmp_path, adapter)._record_runtime_manifest(db, env))

        assert recorded is False
        assert _versions(env) == ("2.0.0", "2.2.5", "2.1.318", "0.2.178")
        assert env.runtime_manifest == MANIFEST_2_0
        assert env.runtime_manifest_at == stamped_at
        db.commit.assert_not_called()


# ===========================================================================
# When it is recorded
# ===========================================================================

class TestRecordedOnEveryBringUp:
    def _adapter(self) -> EnvironmentTestAdapter:
        adapter = EnvironmentTestAdapter()
        adapter.runtime_manifest = MANIFEST_2_0
        return adapter

    def test_start(self, tmp_path):
        adapter, env = self._adapter(), _environment(status="stopped")

        with _lifecycle_io():
            assert asyncio.run(_manager(tmp_path, adapter).start_environment(MagicMock(), env, _agent())) is True

        assert _versions(env) == ("2.0.0", "2.2.5", "2.1.318", "0.2.178")
        assert env.status == "running"

    def test_activate_suspended(self, tmp_path):
        adapter, env = self._adapter(), _environment(status="suspended")

        with _lifecycle_io():
            asyncio.run(_manager(tmp_path, adapter).activate_suspended_environment(MagicMock(), env, _agent()))

        assert _versions(env) == ("2.0.0", "2.2.5", "2.1.318", "0.2.178")
        assert env.status == "running"

    def test_rebuild_of_a_running_env(self, tmp_path):
        adapter, env = self._adapter(), _environment(status="running")
        mgr = _manager(tmp_path, adapter)
        mgr.get_status = AsyncMock(return_value="running")  # type: ignore[method-assign]

        with _lifecycle_io():
            asyncio.run(mgr.rebuild_environment(MagicMock(), env, _agent()))

        assert _versions(env) == ("2.0.0", "2.2.5", "2.1.318", "0.2.178")
        assert env.status == "running"

    def test_rebuild_of_a_stopped_env_reads_nothing(self, tmp_path):
        """No container runs after the rebuild, so there is nothing to ask."""
        adapter, env = self._adapter(), _environment(status="stopped")
        adapter.get_runtime_manifest = AsyncMock(return_value=MANIFEST_2_0)  # type: ignore[method-assign]
        mgr = _manager(tmp_path, adapter)
        mgr.get_status = AsyncMock(return_value="stopped")  # type: ignore[method-assign]

        with _lifecycle_io():
            asyncio.run(mgr.rebuild_environment(MagicMock(), env, _agent()))

        adapter.get_runtime_manifest.assert_not_called()
        assert _versions(env) == (None, None, None, None)

    def test_an_old_core_does_not_fail_the_start(self, tmp_path):
        adapter, env = self._adapter(), _environment(status="stopped", opencode_version="1.19.3")
        adapter.unsupported_endpoints.add("/runtime/manifest")

        with _lifecycle_io():
            assert asyncio.run(_manager(tmp_path, adapter).start_environment(MagicMock(), env, _agent())) is True

        assert env.status == "running"
        assert env.opencode_version == "1.19.3"
