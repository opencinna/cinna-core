"""
Unit tests: image and core move together (core-engine-upgrade plan §4, D6).

``start_environment`` and ``activate_suspended_environment`` already recreate
the container on a new template image tag; ``/app/core`` used to be replaced
only by ``rebuild_environment``, so a plain start after an upgrade would have
run the 1.x adapter against OpenCode 2. Both now call ``_replace_core`` when
``ensure_template_image`` returns a tag other than the stored
``current_image_tag``, and set up the recreated container as new.

MagicMock-driven (no database, no Docker): the heavy lifecycle steps are
AsyncMocks. Version recording after the bring-up is covered in
``test_env_runtime_manifest_recording.py``.

Run: docker compose exec backend python -m pytest tests/unit/test_env_start_replaces_core.py -q
"""

import asyncio
import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models import AgentEnvironment
from app.services.environments import bring_up_lock as lock_module
from app.services.environments.environment_lifecycle import EnvironmentLifecycleManager
from app.services.environments.template_image_service import template_image_service
from tests.stubs.environment_adapter_stub import EnvironmentTestAdapter

OLD_TAG = "cinna-env-general-env:111111111111"
NEW_TAG = "cinna-env-general-env:222222222222"


def _environment(status: str, current_image_tag: str | None) -> AgentEnvironment:
    return AgentEnvironment(
        id=uuid.uuid4(), agent_id=uuid.uuid4(), env_name="general-env",
        instance_name="Default", type="docker", status=status, config={},
        current_image_tag=current_image_tag,
    )


def _agent():
    agent = MagicMock()
    agent.id, agent.owner_id = uuid.uuid4(), uuid.uuid4()
    return agent


def _manager(tmp_path) -> EnvironmentLifecycleManager:
    mgr = EnvironmentLifecycleManager()
    mgr.instances_dir = tmp_path / "instances"
    mgr.templates_dir = tmp_path / "templates"
    adapter = EnvironmentTestAdapter()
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
    mgr._record_runtime_manifest = AsyncMock(return_value=True)  # type: ignore[method-assign]
    return mgr


def _install_current_core(mgr: EnvironmentLifecycleManager, env: AgentEnvironment) -> None:
    """Give the instance a core that already has the token-file reader."""
    core_dir = mgr.instances_dir / str(env.id) / "app" / "core"
    core_dir.mkdir(parents=True)
    (core_dir / "agent_token.py").write_text("")


@contextmanager
def _image(tag: str):
    with (
        patch.object(template_image_service, "ensure_template_image", AsyncMock(return_value=tag)),
        patch("app.services.events.event_service.event_service.emit_event", AsyncMock()),
    ):
        yield


class TestStartReplacesCoreOnANewImage:
    def test_changed_tag_replaces_core_and_sets_up_a_new_container(self, tmp_path):
        mgr, env = _manager(tmp_path), _environment("stopped", OLD_TAG)

        with _image(NEW_TAG):
            asyncio.run(mgr.start_environment(MagicMock(), env, _agent()))

        mgr._replace_core.assert_awaited_once()
        args = mgr._replace_core.await_args.args
        assert args[1] is env
        assert args[3] == mgr.instances_dir / str(env.id)
        assert args[4] == mgr.templates_dir / "general-env"
        mgr._overwrite_infra_files.assert_awaited_once()
        # The container is recreated on the new tag: it is set up as new even
        # though one existed before.
        mgr._setup_new_container.assert_awaited_once()
        assert env.current_image_tag == NEW_TAG
        assert env.status == "running"

    def test_never_built_env_counts_as_changed(self, tmp_path):
        mgr, env = _manager(tmp_path), _environment("stopped", None)

        with _image(NEW_TAG):
            asyncio.run(mgr.start_environment(MagicMock(), env, _agent()))

        mgr._replace_core.assert_awaited_once()

    def test_unchanged_tag_keeps_the_core_but_refreshes_infra_files(self, tmp_path):
        mgr, env = _manager(tmp_path), _environment("stopped", NEW_TAG)
        _install_current_core(mgr, env)

        with _image(NEW_TAG):
            asyncio.run(mgr.start_environment(MagicMock(), env, _agent()))

        mgr._replace_core.assert_not_awaited()
        # Infra files (compose template) are always refreshed.
        mgr._overwrite_infra_files.assert_awaited_once()
        # The existing container is reused, so no new-container setup.
        mgr._setup_new_container.assert_not_awaited()
        assert env.status == "running"

    def test_unchanged_tag_with_an_outdated_core_replaces_it(self, tmp_path):
        # A failed _replace_core after the tag was stamped leaves the old core
        # (no agent_token.py) under an unchanged tag; the next start replaces it.
        mgr, env = _manager(tmp_path), _environment("stopped", NEW_TAG)
        (mgr.instances_dir / str(env.id) / "app" / "core").mkdir(parents=True)

        with _image(NEW_TAG):
            asyncio.run(mgr.start_environment(MagicMock(), env, _agent()))

        mgr._overwrite_infra_files.assert_awaited_once()
        mgr._replace_core.assert_awaited_once()
        mgr._setup_new_container.assert_awaited_once()
        assert env.status == "running"


class TestActivateReplacesCoreOnANewImage:
    def test_changed_tag_replaces_core_and_sets_up_the_recreated_container(self, tmp_path):
        mgr, env = _manager(tmp_path), _environment("suspended", OLD_TAG)

        with _image(NEW_TAG):
            asyncio.run(mgr.activate_suspended_environment(MagicMock(), env, _agent()))

        mgr._replace_core.assert_awaited_once()
        mgr._setup_new_container.assert_awaited_once()
        assert env.current_image_tag == NEW_TAG
        assert env.status == "running"

    def test_unchanged_tag_resumes_and_refreshes_infra_files(self, tmp_path):
        mgr, env = _manager(tmp_path), _environment("suspended", NEW_TAG)
        _install_current_core(mgr, env)

        with _image(NEW_TAG):
            asyncio.run(mgr.activate_suspended_environment(MagicMock(), env, _agent()))

        mgr._replace_core.assert_not_awaited()
        mgr._overwrite_infra_files.assert_awaited_once()
        mgr._setup_new_container.assert_not_awaited()
        mgr._sync_dynamic_data.assert_awaited_once()
        assert env.status == "running"

    def test_unchanged_tag_with_an_outdated_core_replaces_it(self, tmp_path):
        mgr, env = _manager(tmp_path), _environment("suspended", NEW_TAG)

        with _image(NEW_TAG):
            asyncio.run(mgr.activate_suspended_environment(MagicMock(), env, _agent()))

        mgr._overwrite_infra_files.assert_awaited_once()
        mgr._replace_core.assert_awaited_once()
        mgr._setup_new_container.assert_awaited_once()
        assert env.status == "running"


class TestCancelDoesNotSplitImageAndCore:
    """The new tag is stamped before the core is replaced: a cancel lands after both."""

    @pytest.mark.parametrize(
        ("status", "operation"),
        [
            ("stopped", "start_environment"),
            ("suspended", "activate_suspended_environment"),
            ("stopped", "rebuild_environment"),
        ],
    )
    def test_stop_during_the_core_replacement(self, tmp_path, status, operation):
        mgr, env = _manager(tmp_path), _environment(status, OLD_TAG)
        (mgr.templates_dir / "app_core_base" / "core").mkdir(parents=True)
        adapter = mgr.get_adapter(env)
        replaced = []

        async def main():
            replacing = asyncio.Event()

            async def replace_core(*_args):
                holder = lock_module._held[env.id]
                replacing.set()
                while not holder.cancel_requested:
                    await asyncio.sleep(0)
                for _ in range(20):  # time for a wrongly delivered cancel to show
                    await asyncio.sleep(0)
                replaced.append(env.current_image_tag)

            mgr._replace_core = replace_core  # type: ignore[method-assign]
            job = asyncio.create_task(
                getattr(mgr, operation)(MagicMock(), env, _agent())
            )
            await replacing.wait()
            await mgr.stop_environment(MagicMock(), env, on_busy="cancel")
            with pytest.raises(lock_module.BringUpCancelled):
                await job

        with _image(NEW_TAG), patch.object(lock_module, "_POLL_INTERVAL_SECONDS", 0.01):
            asyncio.run(asyncio.wait_for(main(), 10))

        assert replaced == [NEW_TAG]
        assert adapter.start_calls == 0
        assert env.status == "stopped"
