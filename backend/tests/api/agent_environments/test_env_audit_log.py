"""
Env audit log: what lifecycle operations write (agent_env_audit_log plan §10.1).

Coverage (API-only, scenario-based; the adapter is the persistent stub):

  1. Owner start/stop/restart/rebuild → one ``operation`` root each,
     actor ``user`` / trigger ``owner_ui``, ``success``, ``duration_ms`` and
     both version snapshots; restart carries ``stop`` + ``start`` steps and
     rebuild a ``stop`` step under the root's ``operation_id``. The owner list's
     ``roots_only`` / ``include_noise`` params and the owner detail endpoint's
     404/403 contract.
  2. A superuser acting on another user's env → actor ``admin`` / ``admin_ui``.
  3. A failing start → root ``error`` with its own summary/detail, not noise;
     the caller still gets the error.
  4. Step-error rollup (D14): a start whose workspace setup script fails returns
     200, but its root finishes ``error`` with the failing step's
     ``cause``/``summary`` and ``meta.failed_step_id``.
  5. Deleting the env, then the agent → the rows survive (admin list, by the
     old ids) with their denormalized names; agent delete is ``agent_delete``.
  6. Env-core version and content hash in the version snapshots; drift flag
     (``meta.core_version_drift``) when the template core changes under an
     unchanged ``VERSION``, none when ``VERSION`` is bumped or on the first copy.

Notes:
  The "no context → trigger unknown" case calls the writer without any entry
  point and lives in ``tests/unit/test_env_audit_context.py``. Container output
  capture is in ``test_env_audit_output.py``, audited reads in
  ``test_env_audit_reads.py``, retention in ``test_env_audit_retention.py``,
  the admin list in ``admin_environments_test.py`` and the user-delete
  anonymisation in ``tests/api/users/users_delete_env_audit_test.py``.
"""
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from app.core.config import settings
from app.services.environments.adapters.base import CommandResult
from tests.utils.agent import create_agent_via_api
from tests.utils.ai_credential import create_random_ai_credential
from tests.utils.background_tasks import drain_tasks
from tests.utils.env_audit import (
    get_env_action_log_detail,
    get_env_action_logs,
    list_admin_action_logs,
    only_root,
    roots,
    rows_of,
)
from tests.utils.environment import get_environment, list_environments
from tests.utils.user import create_random_user_with_headers, promote_to_developer

_BASE = f"{settings.API_V1_STR}/environments"

_VERSION_KEYS = {
    "image_tag", "image_version", "env_version", "env_core", "env_core_hash",
    "opencode", "claude_code", "claude_agent_sdk", "source",
}


# ── Helpers ──────────────────────────────────────────────────────────────────


def _developer(client: TestClient, superuser_headers: dict[str, str]) -> tuple[dict, dict]:
    """A developer with their own default AI credential: ``(user, headers)``."""
    user, headers = create_random_user_with_headers(client)
    promote_to_developer(client, superuser_headers, user["id"])
    create_random_ai_credential(client, headers, set_default=True)
    return user, headers


def _agent_with_env(client: TestClient, headers: dict[str, str]) -> tuple[dict, dict]:
    """Create an agent, drain its build, return ``(agent, env)`` (env running)."""
    agent = create_agent_via_api(client, headers)
    drain_tasks()
    envs = list_environments(client, headers, agent["id"])
    assert envs["count"] == 1
    env = envs["data"][0]
    assert env["status"] == "running"
    return agent, env


def _post(client: TestClient, headers: dict[str, str], env_id: str, action: str) -> None:
    r = client.post(f"{_BASE}/{env_id}/{action}", headers=headers)
    assert r.status_code == 200, f"{action} failed: {r.text}"
    drain_tasks()


def _template_core(lm) -> Path:
    return lm.templates_dir / "app_core_base" / "core"


# ── Scenario 1: owner lifecycle routes ───────────────────────────────────────


def test_owner_lifecycle_routes_write_one_audited_root_each(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    1. A developer creates an agent: its create/start roots carry
       ``trigger="agent_create"``.
    2. stop, start, restart, rebuild from the owner UI → exactly one new root
       per action, actor = the owner, ``owner_ui``, ``success``, duration and
       both version snapshots set, not noise (explicit UI action).
    3. restart's detail lists a ``stop`` then a ``start`` step under the root's
       ``operation_id``; rebuild's lists a ``stop`` step.
    4. ``roots_only`` hides steps; ``include_noise=false`` hides the routine
       start of the build; ``count`` matches.
    """
    user, headers = _developer(client, superuser_token_headers)
    agent, env = _agent_with_env(client, headers)
    env_id = env["id"]

    created = get_env_action_logs(client, headers, env_id)["data"]
    create_root = only_root(created, "create")
    assert create_root["trigger"] == "agent_create"
    assert create_root["actor_type"] == "user"
    assert create_root["actor_user_id"] == user["id"]
    build_start = only_root(created, "start")
    assert build_start["trigger"] == "agent_create"
    # A start nobody clicked is routine.
    assert build_start["is_noise"] is True

    for action in ("stop", "start", "restart", "rebuild"):
        _post(client, headers, env_id, action)

    rows = get_env_action_logs(client, headers, env_id)["data"]
    ui_roots = [r for r in roots(rows) if r["trigger"] == "owner_ui"]
    assert sorted(r["action"] for r in ui_roots) == ["rebuild", "restart", "start", "stop"]
    for root in ui_roots:
        assert root["kind"] == "operation"
        assert root["operation_id"] == root["id"]
        assert root["status"] == "success", root
        assert root["actor_type"] == "user"
        assert root["actor_user_id"] == user["id"]
        assert root["actor_label"] == user["email"]
        assert root["environment_id"] == env_id
        assert root["agent_id"] == agent["id"]
        assert root["agent_name"] == agent["name"]
        assert root["owner_id"] == user["id"]
        assert root["owner_email"] == user["email"]
        assert root["instance_name"] == env["instance_name"]
        assert root["env_template"] == env["env_name"]
        assert isinstance(root["duration_ms"], int) and root["duration_ms"] >= 0
        assert root["started_at"] is not None and root["finished_at"] is not None
        assert root["is_noise"] is False
        assert set(root["versions_before"]) == _VERSION_KEYS
        assert set(root["versions_after"]) == _VERSION_KEYS

    # Restart = stop + start steps of one operation.
    restart = next(r for r in ui_roots if r["action"] == "restart")
    detail = get_env_action_log_detail(client, headers, env_id, restart["id"])
    assert detail["log"]["id"] == restart["id"]
    step_actions = [s["action"] for s in detail["steps"] if s["action"] in ("stop", "start")]
    assert step_actions == ["stop", "start"]
    for step in detail["steps"]:
        assert step["kind"] == "step"
        assert step["operation_id"] == restart["id"]
        assert step["trigger"] == "owner_ui"
        assert step["status"] == "success"

    rebuild = next(r for r in ui_roots if r["action"] == "rebuild")
    detail = get_env_action_log_detail(client, headers, env_id, rebuild["id"])
    assert "stop" in [s["action"] for s in detail["steps"]]
    assert all(s["operation_id"] == rebuild["id"] for s in detail["steps"])

    # The plain stop/start roots have no lifecycle steps of their own.
    stop_root = next(r for r in ui_roots if r["action"] == "stop")
    assert get_env_action_log_detail(client, headers, env_id, stop_root["id"])["steps"] == []

    # Owner list params.
    all_rows = get_env_action_logs(client, headers, env_id)
    assert all_rows["count"] == len(all_rows["data"])
    assert rows_of(all_rows["data"], kind="step"), "default list includes steps (D12)"

    roots_only = get_env_action_logs(client, headers, env_id, roots_only=True)
    assert roots_only["data"] and all(r["kind"] != "step" for r in roots_only["data"])
    assert roots_only["count"] == len(roots_only["data"])

    quiet = get_env_action_logs(client, headers, env_id, include_noise=False)
    assert all(r["is_noise"] is False for r in quiet["data"])
    assert build_start["id"] not in {r["id"] for r in quiet["data"]}
    assert quiet["count"] == len(quiet["data"]) < all_rows["count"]

    # Newest first.
    stamps = [r["executed_at"] for r in all_rows["data"]]
    assert stamps == sorted(stamps, reverse=True)

    # Pagination.
    page = get_env_action_logs(client, headers, env_id, skip=1, limit=2)
    assert [r["id"] for r in page["data"]] == [r["id"] for r in all_rows["data"][1:3]]
    assert page["count"] == all_rows["count"]


def test_owner_action_log_endpoints_guard_access(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    1. Missing env → 404 on list and detail.
    2. Another user → 403 on list and detail.
    3. A log id of another env, or an unknown id → 404 on the detail.
    4. ``limit`` outside 1..200 → 422.
    5. The superuser may read anyone's env log.
    """
    _, headers = _developer(client, superuser_token_headers)
    _, env = _agent_with_env(client, headers)
    _, other_headers = _developer(client, superuser_token_headers)
    _, other_env = _agent_with_env(client, other_headers)

    mine = get_env_action_logs(client, headers, env["id"])["data"]
    theirs = get_env_action_logs(client, other_headers, other_env["id"])["data"]
    my_log = mine[0]["id"]

    ghost = str(uuid.uuid4())
    assert client.get(f"{_BASE}/{ghost}/action-logs", headers=headers).status_code == 404
    assert client.get(
        f"{_BASE}/{ghost}/action-logs/{my_log}", headers=headers
    ).status_code == 404

    assert client.get(
        f"{_BASE}/{env['id']}/action-logs", headers=other_headers
    ).status_code == 403
    assert client.get(
        f"{_BASE}/{env['id']}/action-logs/{my_log}", headers=other_headers
    ).status_code == 403

    r = client.get(f"{_BASE}/{env['id']}/action-logs/{theirs[0]['id']}", headers=headers)
    assert r.status_code == 404
    r = client.get(f"{_BASE}/{env['id']}/action-logs/{ghost}", headers=headers)
    assert r.status_code == 404

    for bad in (0, 201):
        r = client.get(
            f"{_BASE}/{env['id']}/action-logs", headers=headers, params={"limit": bad}
        )
        assert r.status_code == 422

    as_admin = get_env_action_logs(client, superuser_token_headers, env["id"])
    assert {r["id"] for r in as_admin["data"]} == {r["id"] for r in mine}


# ── Scenario 2: superuser acting on someone else's env ──────────────────────


def test_superuser_acting_on_another_users_env_is_recorded_as_admin(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    1. A developer owns a running env.
    2. The superuser stops it, then the owner starts it.
    3. The stop root: actor ``admin`` (the superuser) / ``admin_ui``, owner still
       the developer. The start root: actor ``user`` / ``owner_ui``.
    """
    user, headers = _developer(client, superuser_token_headers)
    _, env = _agent_with_env(client, headers)
    me = client.get(f"{settings.API_V1_STR}/users/me", headers=superuser_token_headers).json()

    _post(client, superuser_token_headers, env["id"], "stop")
    _post(client, headers, env["id"], "start")

    rows = get_env_action_logs(client, headers, env["id"])["data"]
    stop = only_root(rows, "stop")
    assert stop["actor_type"] == "admin"
    assert stop["trigger"] == "admin_ui"
    assert stop["actor_user_id"] == me["id"]
    assert stop["actor_label"] == me["email"]
    assert stop["owner_id"] == user["id"]
    assert stop["is_noise"] is False

    start = next(r for r in roots(rows, "start") if r["trigger"] != "agent_create")
    assert start["actor_type"] == "user"
    assert start["trigger"] == "owner_ui"
    assert start["actor_user_id"] == user["id"]


# ── Scenario 3: a failing start ──────────────────────────────────────────────


def test_failing_start_records_an_error_root_and_still_fails_the_call(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    1. Stop the env; make the adapter's start raise.
    2. POST /start → 500 carrying the original error text.
    3. The start root is ``error``, not noise, with the exception as its
       ``detail`` and a ``start failed: …`` summary; finished and timed.
    """
    adapter = patch_environment_adapter._test_adapter
    _, headers = _developer(client, superuser_token_headers)
    _, env = _agent_with_env(client, headers)
    _post(client, headers, env["id"], "stop")

    adapter.start = AsyncMock(side_effect=RuntimeError("docker daemon went away"))
    r = client.post(f"{_BASE}/{env['id']}/start", headers=headers)
    drain_tasks()
    assert r.status_code == 500, r.text
    assert "docker daemon went away" in r.json()["detail"]

    rows = get_env_action_logs(client, headers, env["id"])["data"]
    start = next(r for r in roots(rows, "start") if r["trigger"] == "owner_ui")
    assert start["status"] == "error"
    assert start["is_noise"] is False
    assert start["detail"] == "docker daemon went away"
    assert start["summary"] == "start failed: docker daemon went away"
    assert start["finished_at"] is not None
    assert isinstance(start["duration_ms"], int)

    # Errors are never noise: the default admin list shows the root.
    admin_rows = list_admin_action_logs(
        client, superuser_token_headers, environment_id=env["id"]
    )["data"]
    assert start["id"] in {r["id"] for r in admin_rows}


# ── Scenario 4: step-error rollup (D14) ──────────────────────────────────────


def test_failing_workspace_setup_step_rolls_the_start_root_up_to_error(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    1. Stop; the workspace setup script will exit 2.
    2. POST /start → 200 (the env enters critical state, the call succeeds).
    3. The ``workspace_setup_script`` step is ``error``; the start root is
       ``error`` with the step's ``cause``/``summary``,
       ``meta.failed_step_id`` = the step, not noise, and no ``detail`` of its
       own (it did not raise).
    """
    adapter = patch_environment_adapter._test_adapter
    adapter.persistent_container = True
    _, headers = _developer(client, superuser_token_headers)
    _, env = _agent_with_env(client, headers)
    env_id = env["id"]
    _post(client, headers, env_id, "stop")

    workspace = Path(settings.ENV_INSTANCES_DIR) / env_id / "app" / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "agent_env_setup.sh").write_text("exit 2\n")
    adapter.setup_script_result = CommandResult(
        exit_code=2, stdout="E: package xyz not found", stderr=""
    )

    _post(client, headers, env_id, "start")
    current = get_environment(client, headers, env_id)
    assert current["critical_state"] is True
    assert current["critical_cause"] == "setup_script_failed"

    rows = get_env_action_logs(client, headers, env_id)["data"]
    start = next(r for r in roots(rows, "start") if r["trigger"] == "owner_ui")
    detail = get_env_action_log_detail(client, headers, env_id, start["id"])
    failing = [s for s in detail["steps"] if s["status"] == "error"]
    assert [s["action"] for s in failing] == ["workspace_setup_script"]
    step = failing[0]

    assert start["status"] == "error"
    assert start["is_noise"] is False
    assert start["cause"] == step["cause"] == "setup_script_failed"
    assert start["summary"] == step["summary"]
    assert start["meta"]["failed_step_id"] == step["id"]
    assert start["detail"] is None


# ── Scenario 5: rows survive env and agent deletion ──────────────────────────


def test_rows_survive_env_and_agent_deletion(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    1. A developer deletes an agent's env (owner UI): the ``delete`` root (with
       a ``stop`` step) is still listed by the admin endpoint for the old env
       id, with agent/instance/owner names.
    2. The developer creates a second env for the agent and deletes the agent:
       its rows survive, filterable by the old agent id, and its delete root is
       ``agent_delete``.
    """
    user, headers = _developer(client, superuser_token_headers)
    agent, env = _agent_with_env(client, headers)

    r = client.delete(f"{_BASE}/{env['id']}", headers=headers)
    assert r.status_code == 200, r.text
    drain_tasks()

    after = list_admin_action_logs(
        client, superuser_token_headers, environment_id=env["id"], include_steps=True
    )["data"]
    delete_root = only_root(after, "delete")
    assert delete_root["status"] == "success"
    assert delete_root["trigger"] == "owner_ui"
    assert delete_root["agent_name"] == agent["name"]
    assert delete_root["instance_name"] == env["instance_name"]
    assert delete_root["owner_email"] == user["email"]
    assert delete_root["owner_id"] == user["id"]
    steps = [s for s in after if s["operation_id"] == delete_root["id"] and s["kind"] == "step"]
    assert "stop" in [s["action"] for s in steps]
    assert only_root(after, "create")["environment_id"] == env["id"]

    # Second env, then delete the whole agent.
    r = client.post(
        f"{settings.API_V1_STR}/agents/{agent['id']}/environments",
        headers=headers,
        json={"env_name": env["env_name"], "instance_name": "Second"},
    )
    assert r.status_code == 200, r.text
    second = r.json()
    drain_tasks()

    r = client.delete(f"{settings.API_V1_STR}/agents/{agent['id']}", headers=headers)
    assert r.status_code == 200, r.text
    drain_tasks()

    by_agent = list_admin_action_logs(
        client, superuser_token_headers, agent_id=agent["id"], include_noise=True
    )["data"]
    assert {r["environment_id"] for r in by_agent} >= {env["id"], second["id"]}
    agent_delete = [r for r in roots(by_agent, "delete") if r["trigger"] == "agent_delete"]
    assert len(agent_delete) == 1, [(r["action"], r["trigger"]) for r in roots(by_agent)]
    assert agent_delete[0]["environment_id"] == second["id"]
    assert agent_delete[0]["agent_name"] == agent["name"]
    assert agent_delete[0]["instance_name"] == "Second"


# ── Scenario 6: env-core version and hash ────────────────────────────────────


def test_rebuild_records_env_core_version_hash_and_drift(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    1. Create: the template core has no ``VERSION`` → the create root's
       ``versions_after.env_core`` is None, ``env_core_hash`` set; no drift
       flag on a first copy.
    2. Write ``VERSION`` 1.0.0, rebuild → ``versions_after.env_core == "1.0.0"``,
       hash unchanged (``VERSION`` is not hashed), no drift flag.
    3. Change a core source file, same ``VERSION``, rebuild → hash changes and
       ``meta.core_version_drift`` is true.
    4. Change a file again and bump ``VERSION``, rebuild → no drift flag.
    """
    core = _template_core(patch_environment_adapter)
    _, headers = _developer(client, superuser_token_headers)
    _, env = _agent_with_env(client, headers)
    env_id = env["id"]

    create = only_root(get_env_action_logs(client, headers, env_id)["data"], "create")
    assert create["versions_before"]["env_core_hash"] is None
    assert create["versions_after"]["env_core"] is None
    first_hash = create["versions_after"]["env_core_hash"]
    assert isinstance(first_hash, str) and len(first_hash) == 12
    assert not (create["meta"] or {}).get("core_version_drift")

    def _rebuild() -> dict:
        _post(client, headers, env_id, "rebuild")
        rows = get_env_action_logs(client, headers, env_id)["data"]
        return roots(rows, "rebuild")[0]  # newest first

    (core / "VERSION").write_text("1.0.0\n")
    first = _rebuild()
    assert first["versions_after"]["env_core"] == "1.0.0"
    assert first["versions_before"]["env_core"] is None
    assert first["versions_after"]["env_core_hash"] == first_hash
    assert not (first["meta"] or {}).get("core_version_drift")
    assert get_environment(client, headers, env_id)["env_core_version"] == "1.0.0"

    (core / "server_patch.py").write_text("PATCHED = 1\n")
    drifted = _rebuild()
    assert drifted["versions_before"]["env_core_hash"] == first_hash
    assert drifted["versions_after"]["env_core_hash"] != first_hash
    assert drifted["versions_after"]["env_core"] == "1.0.0"
    assert drifted["meta"]["core_version_drift"] is True

    (core / "server_patch.py").write_text("PATCHED = 2\n")
    (core / "VERSION").write_text("1.1.0\n")
    bumped = _rebuild()
    assert bumped["versions_before"]["env_core"] == "1.0.0"
    assert bumped["versions_after"]["env_core"] == "1.1.0"
    assert bumped["versions_after"]["env_core_hash"] != drifted["versions_after"]["env_core_hash"]
    assert not (bumped["meta"] or {}).get("core_version_drift")
