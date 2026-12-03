"""
Unit tests: workspace setup wiring in the environment lifecycle
(agent_env_setup_plan §3).

``_ensure_workspace_setup`` applies apt → pip → ``agent_env_setup.sh`` on a new
container (forced) and, on an existing container, only when the fingerprint of
the three input files differs from the in-container marker.

MagicMock-driven (no database, no Docker), style of
``test_env_start_replaces_core.py``. ``_enter_critical_state`` is an AsyncMock
so the tests assert the cause/summary the lifecycle reports.

Run: docker compose exec backend python -m pytest tests/unit/test_env_workspace_setup_lifecycle.py -q
"""

import asyncio
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.config import settings
from app.models import AgentEnvironment
from app.services.environments import environment_lifecycle as lifecycle_module
from app.services.environments.adapters.base import CommandResult
from app.services.environments.environment_lifecycle import EnvironmentLifecycleManager
from app.services.environments.template_image_service import template_image_service
from app.services.environments.workspace_setup import compute_setup_fingerprint
from tests.stubs.environment_adapter_stub import EnvironmentTestAdapter

TAG = "cinna-env-general-env:111111111111"
RECORD = (
    "app.services.environments.env_audit.writer."
    "EnvAuditWriter.record_step"
)
# The lifecycle wrapper opens an audit root on its own DB session; returning
# None runs the body unaudited, so these unit tests touch no database.
OPEN_OPERATION = (
    "app.services.environments.env_audit.writer."
    "EnvAuditWriter.open_operation"
)


@pytest.fixture(autouse=True)
def _current_core():
    """The instance core is current here; core replacement is covered in
    ``test_env_start_replaces_core.py``."""
    with patch(
        "app.services.environments.environment_lifecycle._core_outdated",
        return_value=False,
    ):
        yield


def _environment(status: str = "stopped", critical: bool = False) -> AgentEnvironment:
    env = AgentEnvironment(
        id=uuid.uuid4(), agent_id=uuid.uuid4(), env_name="general-env",
        instance_name="Default", type="docker", status=status, config={},
        current_image_tag=TAG,
    )
    env.critical_state = critical
    return env


def _agent():
    agent = MagicMock()
    agent.id, agent.owner_id = uuid.uuid4(), uuid.uuid4()
    return agent


def _manager(tmp_path):
    mgr = EnvironmentLifecycleManager()
    mgr.instances_dir = tmp_path / "instances"
    mgr.templates_dir = tmp_path / "templates"
    adapter = EnvironmentTestAdapter()
    adapter._status = "running"  # container alive for the liveness probe
    mgr.get_adapter = lambda environment: adapter  # type: ignore[method-assign]

    def _stamp(db, instance_dir, environment, agent, image_tag=None):
        environment.current_image_tag = image_tag

    mgr._container_exists = AsyncMock(return_value=True)  # type: ignore[method-assign]
    mgr._overwrite_infra_files = AsyncMock()  # type: ignore[method-assign]
    mgr._update_environment_config = MagicMock(side_effect=_stamp)  # type: ignore[method-assign]
    mgr._replace_core = AsyncMock()  # type: ignore[method-assign]
    mgr._sync_dynamic_data = AsyncMock()  # type: ignore[method-assign]
    mgr._clear_critical_state = AsyncMock()  # type: ignore[method-assign]
    mgr._enter_critical_state = AsyncMock()  # type: ignore[method-assign]
    mgr._record_runtime_manifest = AsyncMock(return_value=True)  # type: ignore[method-assign]
    return mgr, adapter


def _workspace(mgr, env) -> Path:
    ws = mgr.instances_dir / str(env.id) / "app" / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    return ws


def _fp(mgr, env) -> str:
    return compute_setup_fingerprint(_workspace(mgr, env))


def _ok(stdout: str = "done") -> CommandResult:
    return CommandResult(exit_code=0, stdout=stdout, stderr="")


@contextmanager
def _runtime():
    with (
        patch.object(template_image_service, "ensure_template_image", AsyncMock(return_value=TAG)),
        patch("app.services.events.event_service.event_service.emit_event", AsyncMock()),
        patch(OPEN_OPERATION, return_value=None),
        patch(RECORD) as record,
    ):
        yield record


def _ensure(mgr, env, *, force=False, reason="files_changed"):
    asyncio.run(
        mgr._ensure_workspace_setup(MagicMock(), env, _agent(), force=force, reason=reason)
    )


def _start(mgr, env):
    asyncio.run(mgr.start_environment(MagicMock(), env, _agent()))


def _critical_kwargs(mgr) -> dict:
    mgr._enter_critical_state.assert_awaited()
    return mgr._enter_critical_state.await_args.kwargs


def _log_rows(record) -> list[dict]:
    return [c.kwargs for c in record.call_args_list]


class TestExistingContainerStart:
    def test_marker_equal_to_fingerprint_does_nothing(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment()
        adapter.setup_marker = _fp(mgr, env)
        adapter.read_setup_marker = AsyncMock(return_value=adapter.setup_marker)

        with _runtime() as record:
            _start(mgr, env)

        assert adapter.install_calls == []
        adapter.read_setup_marker.assert_awaited_once()
        record.assert_not_called()
        mgr._enter_critical_state.assert_not_awaited()
        assert env.status == "running"

    def test_marker_differs_runs_apt_pip_script_in_order_and_writes_marker(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment()
        ws = _workspace(mgr, env)
        (ws / "workspace_requirements.txt").write_text("requests\n")
        adapter.setup_marker = "0" * 64
        adapter.install_system_packages = AsyncMock(wraps=adapter.install_system_packages)
        adapter.install_custom_packages = AsyncMock(wraps=adapter.install_custom_packages)

        with _runtime() as record:
            _start(mgr, env)

        assert adapter.install_calls == ["apt", "pip", "script"]
        timeout = settings.WORKSPACE_SETUP_STEP_TIMEOUT_SECONDS
        adapter.install_system_packages.assert_awaited_once_with(timeout=timeout)
        adapter.install_custom_packages.assert_awaited_once_with(timeout=timeout)
        assert adapter.setup_marker == compute_setup_fingerprint(ws)
        mgr._enter_critical_state.assert_not_awaited()
        rows = _log_rows(record)
        assert [r["action"] for r in rows] == ["workspace_setup"]
        assert rows[0]["status"] == "success"
        assert rows[0]["summary"] == (
            "Workspace setup ran (files_changed): apt ok, pip ok, no script"
        )

    def test_missing_marker_runs_installs(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment()
        adapter.read_setup_marker = AsyncMock(return_value=None)

        with _runtime():
            _start(mgr, env)

        assert adapter.install_calls == ["apt", "pip", "script"]
        assert adapter.setup_marker == _fp(mgr, env)

    def test_script_present_and_ok_logs_script_success_row(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment()
        adapter.setup_script_result = _ok("installed jq")

        with _runtime() as record:
            _ensure(mgr, env)

        rows = {r["action"]: r for r in _log_rows(record)}
        assert rows["workspace_setup_script"]["status"] == "success"
        assert rows["workspace_setup_script"]["summary"].startswith(
            "agent_env_setup.sh completed in "
        )
        assert rows["workspace_setup_script"]["detail"] == "installed jq"
        assert rows["workspace_setup"]["summary"] == (
            "Workspace setup ran (files_changed): apt ok, pip ok, script ok"
        )

    def test_marker_write_failure_is_swallowed(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment()
        adapter.write_setup_marker = AsyncMock(side_effect=Exception("read-only fs"))

        with _runtime():
            _ensure(mgr, env)

        assert adapter.install_calls == ["apt", "pip", "script"]
        mgr._enter_critical_state.assert_not_awaited()


class TestFailures:
    def test_pip_failure_skips_script_and_marker(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment()
        (_workspace(mgr, env) / "agent_env_setup.sh").write_text("echo hi\n")
        adapter.install_custom_packages = AsyncMock(side_effect=Exception("no matching dist"))
        adapter.setup_script_result = _ok()

        with _runtime() as record:
            _ensure(mgr, env)

        assert adapter.install_calls == ["apt"]  # pip raised before logging; script never ran
        assert adapter.setup_marker is None
        kwargs = _critical_kwargs(mgr)
        assert kwargs["cause"] == "package_install_failed"
        assert kwargs["action"] == "package_install"
        assert kwargs["summary"] == "Failed to install custom packages"
        assert "no matching dist" in kwargs["detail"]
        skipped = [r for r in _log_rows(record) if r["action"] == "workspace_setup_script"]
        assert [(r["status"], r["summary"]) for r in skipped] == [
            ("skipped", "Skipped: an earlier install step failed")
        ]
        assert not [r for r in _log_rows(record) if r["action"] == "workspace_setup"]

    def test_pip_failure_without_script_file_records_no_skipped_row(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment()
        adapter.install_custom_packages = AsyncMock(side_effect=Exception("boom"))

        with _runtime() as record:
            _ensure(mgr, env)

        assert "script" not in adapter.install_calls
        assert _log_rows(record) == []

    def test_apt_failure_uses_system_package_cause_and_pip_still_runs(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment()
        adapter.install_system_packages = AsyncMock(side_effect=Exception("E: unable to locate"))

        with _runtime():
            _ensure(mgr, env)

        kwargs = _critical_kwargs(mgr)
        assert kwargs["cause"] == "system_package_install_failed"
        assert kwargs["action"] == "system_package_install"
        assert kwargs["summary"] == "Failed to install system packages"
        assert adapter.install_calls == ["pip"]  # apt mock bypasses the stub's own log
        assert adapter.setup_marker is None

    def test_script_exit_1_enters_critical_with_tail_detail(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment()
        adapter.setup_script_result = CommandResult(exit_code=1, stdout="E: failed", stderr="")

        with _runtime():
            _ensure(mgr, env)

        kwargs = _critical_kwargs(mgr)
        assert kwargs["cause"] == "setup_script_failed"
        assert kwargs["action"] == "workspace_setup_script"
        assert kwargs["summary"] == "agent_env_setup.sh exited with code 1"
        assert kwargs["detail"] == "E: failed"
        assert adapter.setup_marker is None

    @pytest.mark.parametrize(
        "code,expected",
        [
            (124, "agent_env_setup.sh timed out after {T} s"),
            (137, "agent_env_setup.sh timed out or was killed (exit 137) after {T} s"),
        ],
    )
    def test_script_timeout_says_timed_out(self, tmp_path, code, expected):
        mgr, adapter = _manager(tmp_path)
        env = _environment()
        adapter.setup_script_result = CommandResult(exit_code=code, stdout="", stderr="")

        with _runtime():
            _ensure(mgr, env)

        summary = _critical_kwargs(mgr)["summary"]
        assert "timed out" in summary
        assert summary == expected.format(T=settings.WORKSPACE_SETUP_STEP_TIMEOUT_SECONDS)
        assert adapter.setup_marker is None

    def test_failed_run_leaves_the_marker_cleared(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment()
        adapter.setup_marker = "0" * 64
        adapter.install_custom_packages = AsyncMock(side_effect=Exception("boom"))

        with _runtime():
            _ensure(mgr, env)

        assert adapter.setup_marker is None

    def test_up_to_date_marker_is_not_cleared(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment()
        adapter.setup_marker = _fp(mgr, env)
        adapter.clear_setup_marker = AsyncMock()

        with _runtime():
            _ensure(mgr, env)

        adapter.clear_setup_marker.assert_not_awaited()
        assert adapter.install_calls == []

    def test_forced_run_does_not_need_to_clear_the_marker(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment()
        adapter.clear_setup_marker = AsyncMock()

        with _runtime():
            _ensure(mgr, env, force=True, reason="new_container")

        adapter.clear_setup_marker.assert_not_awaited()

    def test_script_exec_failed_enters_critical_when_container_alive(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment()
        adapter.setup_script_result = CommandResult(
            exit_code=1, stdout="", stderr="api error", exec_failed=True
        )

        with _runtime():
            _ensure(mgr, env)

        kwargs = _critical_kwargs(mgr)
        assert kwargs["cause"] == "setup_script_failed"
        assert kwargs["summary"] == "Could not run agent_env_setup.sh"
        assert "api error" in kwargs["detail"]
        assert adapter.setup_marker is None

    def test_script_raising_with_container_gone_reraises(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment()
        adapter._status = "stopped"
        adapter.run_workspace_setup_script = AsyncMock(side_effect=RuntimeError("gone"))

        with _runtime(), pytest.raises(RuntimeError, match="gone"):
            _ensure(mgr, env)

        mgr._enter_critical_state.assert_not_awaited()

    def test_install_failure_with_container_gone_reraises(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment()
        adapter._status = "stopped"
        adapter.install_system_packages = AsyncMock(side_effect=RuntimeError("gone"))

        with _runtime(), pytest.raises(RuntimeError, match="gone"):
            _ensure(mgr, env)


class TestRecoveryOfACriticalEnvironment:
    def test_installs_now_pass_clears_critical(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment(critical=True)
        adapter.setup_marker = None

        with _runtime():
            _start(mgr, env)

        mgr._enter_critical_state.assert_not_awaited()
        mgr._clear_critical_state.assert_awaited_once()
        assert adapter.setup_marker == _fp(mgr, env)

    def test_installs_still_failing_does_not_clear_critical(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment(critical=True)
        adapter.install_custom_packages = AsyncMock(side_effect=Exception("still broken"))

        with _runtime():
            _start(mgr, env)

        mgr._enter_critical_state.assert_awaited_once()
        mgr._clear_critical_state.assert_not_awaited()
        assert adapter.setup_marker is None  # retried on the next start


class TestActivateSuspended:
    def test_no_image_change_uses_the_compare_path(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment("suspended")
        adapter.setup_marker = "0" * 64

        with _runtime():
            asyncio.run(mgr.activate_suspended_environment(MagicMock(), env, _agent()))

        assert adapter.install_calls == ["apt", "pip", "script"]
        assert adapter.setup_marker == _fp(mgr, env)
        assert env.status == "running"

    def test_no_image_change_matching_marker_installs_nothing(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment("suspended")
        adapter.setup_marker = _fp(mgr, env)

        with _runtime():
            asyncio.run(mgr.activate_suspended_environment(MagicMock(), env, _agent()))

        assert adapter.install_calls == []

    def test_image_change_goes_through_new_container_setup(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment("suspended")
        env.current_image_tag = "cinna-env-general-env:old"
        adapter.setup_marker = _fp(mgr, env)  # even an up-to-date marker is ignored
        adapter.read_setup_marker = AsyncMock(return_value=adapter.setup_marker)

        with _runtime():
            asyncio.run(mgr.activate_suspended_environment(MagicMock(), env, _agent()))

        assert adapter.install_calls == ["apt", "pip", "script"]
        adapter.read_setup_marker.assert_not_awaited()


class TestNewContainer:
    def test_forced_setup_never_reads_the_marker(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment()
        adapter.setup_marker = _fp(mgr, env)  # up to date, still ignored
        adapter.read_setup_marker = AsyncMock(return_value=adapter.setup_marker)

        with _runtime() as record:
            _ensure(mgr, env, force=True, reason="new_container")

        adapter.read_setup_marker.assert_not_awaited()
        assert adapter.install_calls == ["apt", "pip", "script"]
        rows = _log_rows(record)
        assert rows[-1]["summary"] == (
            "Workspace setup ran (new_container): apt ok, pip ok, no script"
        )

    def test_start_without_existing_container_calls_setup_new_container(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        mgr._container_exists = AsyncMock(return_value=False)  # type: ignore[method-assign]
        mgr._setup_new_container = AsyncMock()  # type: ignore[method-assign]
        mgr._ensure_workspace_setup = AsyncMock()  # type: ignore[method-assign]
        env = _environment()

        with _runtime():
            _start(mgr, env)

        mgr._setup_new_container.assert_awaited_once()
        mgr._ensure_workspace_setup.assert_not_awaited()

    def test_setup_new_container_forces_with_new_container_reason(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        mgr._ensure_workspace_setup = AsyncMock()  # type: ignore[method-assign]
        env = _environment()

        with _runtime(), patch.object(
            EnvironmentLifecycleManager, "_install_workspace_plugins", AsyncMock(), create=True
        ):
            try:
                asyncio.run(mgr._setup_new_container(MagicMock(), env, _agent()))
            except Exception:
                pass  # later steps (plugins/prompts) are out of scope here

        kwargs = mgr._ensure_workspace_setup.await_args.kwargs
        assert kwargs == {"force": True, "reason": "new_container"}

    def test_existing_container_start_passes_files_changed_force_false(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        mgr._ensure_workspace_setup = AsyncMock()  # type: ignore[method-assign]
        env = _environment()

        with _runtime():
            _start(mgr, env)

        kwargs = mgr._ensure_workspace_setup.await_args.kwargs
        assert kwargs == {"force": False, "reason": "files_changed"}


class TestNewContainerStepsAfterFailedSetup:
    """A setup failure on a live container must not skip plugins / prompt sync."""

    def _run_setup_new_container(self, mgr, env):
        mgr._sync_plugins_to_environment = AsyncMock()  # type: ignore[method-assign]
        reconcile = AsyncMock()
        with _runtime(), patch(
            "app.services.environments.environment_service."
            "EnvironmentService.reconcile_agent_prompts",
            reconcile,
        ):
            asyncio.run(mgr._setup_new_container(MagicMock(), env, _agent()))
        return reconcile

    def test_install_failure_still_syncs_plugins_and_prompts(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment()
        adapter.install_custom_packages = AsyncMock(side_effect=Exception("no matching dist"))

        reconcile = self._run_setup_new_container(mgr, env)

        kwargs = _critical_kwargs(mgr)
        assert kwargs["cause"] == "package_install_failed"
        assert "no matching dist" in kwargs["detail"]
        mgr._sync_plugins_to_environment.assert_awaited_once()
        reconcile.assert_awaited_once()
        assert reconcile.await_args.kwargs == {"prefer": "db"}

    def test_script_exit_1_still_syncs_plugins_and_prompts(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment()
        adapter.setup_script_result = CommandResult(exit_code=1, stdout="E: failed", stderr="")

        reconcile = self._run_setup_new_container(mgr, env)

        assert _critical_kwargs(mgr)["cause"] == "setup_script_failed"
        mgr._sync_plugins_to_environment.assert_awaited_once()
        reconcile.assert_awaited_once()
        assert reconcile.await_args.kwargs == {"prefer": "db"}


class TestContainerReplacementDetection:
    """``adapter.start()`` may swap the container (compose recreates it)."""

    @staticmethod
    def _ids(adapter, before, after):
        """get_container_id returns ``before`` on the first call, ``after`` after."""
        adapter.get_container_id = AsyncMock(side_effect=[before, after])

    @staticmethod
    def _spy(mgr):
        mgr._ensure_workspace_setup = AsyncMock()  # type: ignore[method-assign]
        mgr._setup_new_container = AsyncMock()  # type: ignore[method-assign]

    @pytest.mark.parametrize("runner", ["start", "activate"])
    def test_same_id_checks_fingerprint_only(self, tmp_path, runner):
        mgr, adapter = _manager(tmp_path)
        self._spy(mgr)
        self._ids(adapter, "c-1", "c-1")
        env = _environment("suspended" if runner == "activate" else "stopped")

        with _runtime():
            self._run(mgr, env, runner)

        assert mgr._ensure_workspace_setup.await_args.kwargs == {
            "force": False, "reason": "files_changed",
        }
        mgr._setup_new_container.assert_not_awaited()

    @pytest.mark.parametrize("runner", ["start", "activate"])
    def test_changed_id_forces_full_setup_without_new_container_steps(
        self, tmp_path, runner, caplog, monkeypatch
    ):
        # Alembic's fileConfig (session setup_db) can leave this logger disabled.
        monkeypatch.setattr(lifecycle_module.logger, "disabled", False)
        mgr, adapter = _manager(tmp_path)
        self._spy(mgr)
        self._ids(adapter, "c-1", "c-2")
        env = _environment("suspended" if runner == "activate" else "stopped")

        with _runtime(), caplog.at_level("INFO"):
            self._run(mgr, env, runner)

        assert mgr._ensure_workspace_setup.await_args.kwargs == {
            "force": True, "reason": "new_container",
        }
        mgr._setup_new_container.assert_not_awaited()
        assert (
            f"Container replaced on start for environment {env.id} "
            "(c-1 -> c-2); running full workspace setup"
        ) in caplog.text

    @pytest.mark.parametrize("runner", ["start", "activate"])
    @pytest.mark.parametrize("before,after", [(None, "c-2"), ("c-1", None), (None, None)])
    def test_unknown_id_on_either_side_forces_full_setup(
        self, tmp_path, runner, before, after
    ):
        mgr, adapter = _manager(tmp_path)
        self._spy(mgr)
        self._ids(adapter, before, after)
        env = _environment("suspended" if runner == "activate" else "stopped")

        with _runtime():
            self._run(mgr, env, runner)

        assert mgr._ensure_workspace_setup.await_args.kwargs == {
            "force": True, "reason": "new_container",
        }
        mgr._setup_new_container.assert_not_awaited()

    def test_replaced_container_with_current_marker_still_installs(self, tmp_path):
        mgr, adapter = _manager(tmp_path)
        env = _environment()
        adapter.replace_container_on_start = True
        adapter.setup_marker = _fp(mgr, env)

        with _runtime():
            _start(mgr, env)

        assert adapter.install_calls == ["apt", "pip", "script"]

    @staticmethod
    def _run(mgr, env, runner):
        if runner == "start":
            _start(mgr, env)
        else:
            asyncio.run(mgr.activate_suspended_environment(MagicMock(), env, _agent()))
