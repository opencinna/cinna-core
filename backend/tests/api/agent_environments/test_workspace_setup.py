"""
Integration tests for workspace setup on environment start
(agent_env_setup_plan §3, §12).

Coverage (API-only; the adapter is the persistent stub with
``persistent_container=True`` so a stop → start takes the existing-container
path and compares the workspace fingerprint with the in-container marker):

  1. Edit ``workspace_requirements.txt`` while stopped → start re-runs
     apt + pip and the action log shows a ``workspace_setup`` success row.
  2. Stop → start with unchanged inputs → no install calls.
  3. ``agent_env_setup.sh`` exit 2 → env stays ``running`` but critical with
     cause ``setup_script_failed``; the action-log row carries the log tail.
  4. A bundle revision that adds ``agent_env_setup.sh``: after apply-update
     the install runs the script.

Seeding: files are written under
``Path(settings.ENV_INSTANCES_DIR) / env_id / "app" / "workspace"`` (see the
``tests/utils/bundle.py`` docstring). The stub's script result is independent
of the file on disk; the file only drives the fingerprint.
"""
from pathlib import Path

from fastapi.testclient import TestClient

from app.core.config import settings
from app.services.environments.adapters.base import CommandResult
from tests.utils.agent import create_agent_via_api
from tests.utils.background_tasks import drain_tasks
from tests.utils.agent_api_keys import make_developer
from tests.utils.bundle import (
    apply_install_update,
    install_bundle,
    make_bundle_public,
    publish_bundle,
    publish_bundle_revision,
)
from tests.utils.environment import (
    get_environment,
    list_environments,
    stop_environment,
)

_BASE = f"{settings.API_V1_STR}/environments"


# ── Helpers ──────────────────────────────────────────────────────────────────


def _workspace(env_id: str) -> Path:
    ws = Path(settings.ENV_INSTANCES_DIR) / env_id / "app" / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    return ws


def _make_agent_and_env(
    client: TestClient, headers: dict[str, str], adapter, name: str
) -> tuple[dict, str]:
    """Create an agent, drain its first (new-container) setup, return (agent, env_id)."""
    adapter.persistent_container = True
    agent = create_agent_via_api(client, headers, name=name)
    drain_tasks()
    envs = list_environments(client, headers, agent["id"])
    assert envs["count"] == 1
    env_id = envs["data"][0]["id"]
    assert get_environment(client, headers, env_id)["status"] == "running"
    return agent, env_id


def _start(client: TestClient, headers: dict[str, str], env_id: str) -> None:
    r = client.post(f"{_BASE}/{env_id}/start", headers=headers)
    assert r.status_code == 200, r.text
    drain_tasks()


def _action_logs(client: TestClient, headers: dict[str, str], env_id: str) -> list[dict]:
    r = client.get(f"{_BASE}/{env_id}/action-logs", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["data"]


# ── Scenario 1: edited input file → re-run on next start ─────────────────────


def test_edit_requirements_while_stopped_reruns_installs_on_start(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    1. Create agent (new container: forced setup, marker written)
    2. Stop, edit workspace_requirements.txt, start
    3. install_calls gains apt + pip; action log has a workspace_setup success row
    """
    headers = superuser_token_headers
    adapter = patch_environment_adapter._test_adapter
    _, env_id = _make_agent_and_env(client, headers, adapter, "Setup Edit Agent")
    assert adapter.setup_marker is not None, "first setup must write the marker"

    stop_environment(client, headers, env_id)
    (_workspace(env_id) / "workspace_requirements.txt").write_text("requests==2.32.0\n")
    adapter.install_calls.clear()

    _start(client, headers, env_id)

    assert adapter.install_calls[:2] == ["apt", "pip"]
    env = get_environment(client, headers, env_id)
    assert env["status"] == "running"
    assert env["critical_state"] is False
    rows = [r for r in _action_logs(client, headers, env_id) if r["action"] == "workspace_setup"]
    assert rows, "expected a workspace_setup action-log row"
    assert all(r["status"] == "success" for r in rows)
    assert any("files_changed" in r["summary"] for r in rows)


# ── Scenario 2: unchanged inputs → nothing runs ──────────────────────────────


def test_stop_start_with_unchanged_inputs_runs_no_installs(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    headers = superuser_token_headers
    adapter = patch_environment_adapter._test_adapter
    _, env_id = _make_agent_and_env(client, headers, adapter, "Setup Unchanged Agent")
    rows_before = [
        r for r in _action_logs(client, headers, env_id) if r["action"] == "workspace_setup"
    ]
    stop_environment(client, headers, env_id)
    adapter.install_calls.clear()

    _start(client, headers, env_id)

    assert adapter.install_calls == []
    rows_after = [
        r for r in _action_logs(client, headers, env_id) if r["action"] == "workspace_setup"
    ]
    assert len(rows_after) == len(rows_before)
    assert get_environment(client, headers, env_id)["status"] == "running"


# ── Scenario 3: failing setup script → critical, env stays usable ────────────


def test_setup_script_exit_2_enters_critical_state_and_logs_detail(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    1. Create agent; stop; add agent_env_setup.sh; script will exit 2
    2. Start → env status stays running, critical_cause == setup_script_failed
    3. Action log has a workspace_setup_script error row with the output tail
    4. The marker is not written, so the next start retries
    """
    headers = superuser_token_headers
    adapter = patch_environment_adapter._test_adapter
    _, env_id = _make_agent_and_env(client, headers, adapter, "Setup Script Fail Agent")

    stop_environment(client, headers, env_id)
    (_workspace(env_id) / "agent_env_setup.sh").write_text("exit 2\n")
    adapter.setup_script_result = CommandResult(
        exit_code=2, stdout="E: package xyz not found", stderr=""
    )
    adapter.install_calls.clear()

    _start(client, headers, env_id)

    env = get_environment(client, headers, env_id)
    assert env["status"] == "running"
    assert env["critical_state"] is True
    assert env["critical_cause"] == "setup_script_failed"
    assert adapter.install_calls == ["apt", "pip", "script"]
    # A run that starts installs invalidates the marker first; a failure leaves
    # it cleared, so the next start retries.
    assert adapter.setup_marker is None

    rows = [
        r for r in _action_logs(client, headers, env_id)
        if r["action"] == "workspace_setup_script"
    ]
    assert len(rows) == 1
    assert rows[0]["status"] == "error"
    assert rows[0]["cause"] == "setup_script_failed"
    assert rows[0]["summary"] == "agent_env_setup.sh exited with code 2"
    assert "package xyz not found" in rows[0]["detail"]

    # Fixing the script clears critical on the next start (marker still old).
    stop_environment(client, headers, env_id)
    adapter.setup_script_result = CommandResult(exit_code=0, stdout="ok", stderr="")
    _start(client, headers, env_id)

    env = get_environment(client, headers, env_id)
    assert env["critical_state"] is False
    assert env["status"] == "running"


# ── Scenario 4: apply-update delivering agent_env_setup.sh ───────────────────


def test_apply_update_with_new_setup_script_runs_it_on_the_install(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    1. Publisher publishes rev 1 (no script); consumer installs it
    2. Publisher adds agent_env_setup.sh and publishes rev 2
    3. Consumer applies the update → the install's start runs the script
    """
    adapter = patch_environment_adapter._test_adapter
    adapter.persistent_container = True
    _, pub_headers = make_developer(client, superuser_token_headers)
    agent = create_agent_via_api(client, pub_headers, name="Setup Bundle Publisher")
    drain_tasks()
    fresh = publish_bundle(client, pub_headers, agent["id"])
    make_bundle_public(client, pub_headers, fresh["bundle_uuid"])
    bundle_id = fresh["bundle_id"]

    _, con_headers = make_developer(client, superuser_token_headers)
    install = install_bundle(client, con_headers, bundle_id)
    con_envs = list_environments(client, con_headers, install["id"])
    assert con_envs["count"] == 1

    pub_env_id = list_environments(client, pub_headers, agent["id"])["data"][0]["id"]
    (_workspace(pub_env_id) / "agent_env_setup.sh").write_text("echo setup\n")
    adapter.setup_script_result = CommandResult(exit_code=0, stdout="setup done", stderr="")
    publish_bundle_revision(client, pub_headers, agent["id"], notes="adds setup script")
    drain_tasks()
    adapter.install_calls.clear()
    adapter.setup_marker = None

    apply_install_update(client, con_headers, install["id"])

    assert "script" in adapter.install_calls


# ── Scenario 5: container replaced by start → full setup ─────────────────────


def test_replaced_container_on_start_runs_full_setup_with_unchanged_files(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    1. Create agent (first setup writes the marker)
    2. Stop; the next start replaces the container (new id, marker lost)
    3. Inputs unchanged, yet installs run and the log says new_container
    """
    headers = superuser_token_headers
    adapter = patch_environment_adapter._test_adapter
    _, env_id = _make_agent_and_env(client, headers, adapter, "Setup Replaced Agent")
    stop_environment(client, headers, env_id)
    adapter.replace_container_on_start = True
    adapter.install_calls.clear()

    _start(client, headers, env_id)

    assert adapter.install_calls[:2] == ["apt", "pip"]
    env = get_environment(client, headers, env_id)
    assert env["status"] == "running"
    assert env["critical_state"] is False
    rows = [r for r in _action_logs(client, headers, env_id) if r["action"] == "workspace_setup"]
    assert any(
        r["summary"].startswith("Workspace setup ran (new_container)") for r in rows
    )


def test_kept_container_on_start_with_unchanged_files_runs_no_installs(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    headers = superuser_token_headers
    adapter = patch_environment_adapter._test_adapter
    _, env_id = _make_agent_and_env(client, headers, adapter, "Setup Kept Agent")
    stop_environment(client, headers, env_id)
    adapter.replace_container_on_start = False
    adapter.install_calls.clear()

    _start(client, headers, env_id)

    assert adapter.install_calls == []
