"""
Integration tests for the agent-environments API.

Five scenario-based tests covering the full surface:
  1. Lifecycle     — CRUD, field verification, delete/404
  2. Multi-image   — multiple env_name templates, count and name checks
  3. Activation    — activate second environment, active flag flips
  4. Auth/ownership — unauthenticated, other-user, and non-existent-ID guards
  5. Defaults       — default field values on auto-created environment
"""

import uuid

from unittest.mock import AsyncMock, patch

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from app.models import AgentEnvironment
from app.services.environments import bring_up_lock, environment_service
from tests.utils.agent import create_agent_via_api
from tests.utils.background_tasks import drain_tasks
from tests.utils.environment import (
    activate_environment,
    create_environment,
    delete_environment,
    get_environment,
    list_environments,
    set_environment_status,
    update_environment,
)
from tests.utils.user import create_random_user, user_authentication_headers

_BASE = f"{settings.API_V1_STR}/environments"


# ---------------------------------------------------------------------------
# Scenario 1: Full CRUD lifecycle
# ---------------------------------------------------------------------------

def test_environment_full_lifecycle(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    Full CRUD lifecycle for environments:
      1.  Create agent — auto-creates default environment
      2.  List environments → default env present with expected fields
      3.  GET by ID → all AgentEnvironmentPublic fields present
      4.  Update instance_name → change persisted
      5.  Verify update via GET
      6.  Delete environment
      7.  Verify it returns 404
    """
    # ── Phase 1: Create agent (auto-creates default environment) ──────────
    agent = create_agent_via_api(client, superuser_token_headers)
    agent_id = agent["id"]
    # Drain background tasks so the environment build completes and is activated.
    drain_tasks()

    # ── Phase 2: List → default environment present ───────────────────────
    result = list_environments(client, superuser_token_headers, agent_id)
    assert result["count"] == 1
    envs = result["data"]
    assert len(envs) == 1

    default_env = envs[0]
    assert default_env["env_name"] == settings.DEFAULT_AGENT_ENV_NAME
    assert default_env["status"] == "running"
    assert default_env["is_active"] is True
    assert default_env["agent_id"] == agent_id

    env_id = default_env["id"]

    # ── Phase 3: GET by ID → all fields present ───────────────────────────
    fetched = get_environment(client, superuser_token_headers, env_id)
    assert fetched["id"] == env_id
    assert fetched["agent_id"] == agent_id
    assert fetched["env_name"] == settings.DEFAULT_AGENT_ENV_NAME
    assert "env_version" in fetched
    assert "instance_name" in fetched
    assert "type" in fetched
    assert "status" in fetched
    assert "is_active" in fetched
    assert "created_at" in fetched
    assert "updated_at" in fetched
    assert "agent_sdk_conversation" in fetched
    assert "agent_sdk_building" in fetched
    assert "use_default_ai_credentials" in fetched
    assert "conversation_ai_credential_id" in fetched
    assert "building_ai_credential_id" in fetched

    # ── Phase 4: Update instance_name ────────────────────────────────────
    updated = update_environment(
        client, superuser_token_headers, env_id, instance_name="Production"
    )
    assert updated["instance_name"] == "Production"
    assert updated["id"] == env_id

    # ── Phase 5: Verify update persisted via GET ──────────────────────────
    re_fetched = get_environment(client, superuser_token_headers, env_id)
    assert re_fetched["instance_name"] == "Production"

    # ── Phase 6: Delete environment ───────────────────────────────────────
    deleted = delete_environment(client, superuser_token_headers, env_id)
    assert "message" in deleted

    # ── Phase 7: Verify gone → 404 ───────────────────────────────────────
    r = client.get(f"{_BASE}/{env_id}", headers=superuser_token_headers)
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# Scenario 2: Multi-image environment templates
# ---------------------------------------------------------------------------

def test_multi_image_environment_templates(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    Multiple environment templates for a single agent:
      1.  Create agent → default python-env-advanced environment
      2.  List → env_name matches DEFAULT_AGENT_ENV_NAME
      3.  Set up general-env template directory
      4.  Create second environment with env_name="general-env"
      5.  List → count=2, both template names present
      6.  GET each environment → env_name matches creation params
    """
    # ── Phase 1: Create agent → default environment ───────────────────────
    agent = create_agent_via_api(client, superuser_token_headers)
    agent_id = agent["id"]

    # ── Phase 2: List → default env_name ─────────────────────────────────
    result = list_environments(client, superuser_token_headers, agent_id)
    assert result["count"] == 1
    assert result["data"][0]["env_name"] == settings.DEFAULT_AGENT_ENV_NAME

    first_env_id = result["data"][0]["id"]

    # ── Phase 3: Set up general-env template directory ────────────────────
    lm = patch_environment_adapter
    general_template = lm.templates_dir / "general-env"
    general_template.mkdir(parents=True, exist_ok=True)
    (general_template / "docker-compose.template.yml").write_text(
        "version: '3'\nservices:\n  agent:\n    image: test-general\n"
        "    ports:\n      - '${AGENT_PORT}:8000'\n"
    )

    # ── Phase 4: Create second environment ───────────────────────────────
    second_env = create_environment(
        client, superuser_token_headers, agent_id,
        env_name="general-env",
        instance_name="General Purpose",
    )
    assert second_env["env_name"] == "general-env"
    assert second_env["instance_name"] == "General Purpose"

    second_env_id = second_env["id"]

    # ── Phase 5: List → count=2, both names present ───────────────────────
    result = list_environments(client, superuser_token_headers, agent_id)
    assert result["count"] == 2
    env_names = {e["env_name"] for e in result["data"]}
    assert settings.DEFAULT_AGENT_ENV_NAME in env_names
    assert "general-env" in env_names

    # ── Phase 6: GET each → env_name matches ─────────────────────────────
    first = get_environment(client, superuser_token_headers, first_env_id)
    assert first["env_name"] == settings.DEFAULT_AGENT_ENV_NAME

    second = get_environment(client, superuser_token_headers, second_env_id)
    assert second["env_name"] == "general-env"


# ---------------------------------------------------------------------------
# Scenario 3: Environment activation flow
# ---------------------------------------------------------------------------

def test_environment_activation_flow(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    Activation flips the active flag between environments:
      1.  Create agent → env1 is active
      2.  Create second environment (env2)
      3.  Confirm env1 is active via list
      4.  Activate env2
      5.  List → env2 is active, env1 is not
    """
    # ── Phase 1: Create agent → env1 is active ───────────────────────────
    agent = create_agent_via_api(client, superuser_token_headers)
    agent_id = agent["id"]
    # Drain so the default env build completes and env1 becomes active.
    drain_tasks()

    result = list_environments(client, superuser_token_headers, agent_id)
    assert result["count"] == 1
    env1 = result["data"][0]
    env1_id = env1["id"]
    assert env1["is_active"] is True

    # ── Phase 2: Create second environment ───────────────────────────────
    env2 = create_environment(
        client, superuser_token_headers, agent_id,
        instance_name="Secondary",
    )
    env2_id = env2["id"]
    # Drain the env2 build task (no auto_start, so is_active stays False).
    drain_tasks()

    # ── Phase 3: Confirm env1 is still active ─────────────────────────────
    result = list_environments(client, superuser_token_headers, agent_id)
    assert result["count"] == 2
    env_map = {e["id"]: e for e in result["data"]}
    assert env_map[env1_id]["is_active"] is True
    assert env_map[env2_id]["is_active"] is False

    # ── Phase 4: Activate env2 ────────────────────────────────────────────
    updated_agent = activate_environment(
        client, superuser_token_headers, agent_id, env2_id
    )
    assert updated_agent["id"] == agent_id
    assert updated_agent["active_environment_id"] == env2_id
    # Drain so the background _activate_environment_background task runs and
    # flips is_active flags and starts the environment.
    drain_tasks()

    # ── Phase 5: List → env2 active, env1 not active ─────────────────────
    result = list_environments(client, superuser_token_headers, agent_id)
    env_map = {e["id"]: e for e in result["data"]}
    assert env_map[env2_id]["is_active"] is True
    assert env_map[env1_id]["is_active"] is False


# ---------------------------------------------------------------------------
# Scenario 4: Auth guards and ownership checks
# ---------------------------------------------------------------------------

def test_environment_auth_and_ownership(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    Auth guards and ownership enforcement:
      1.  Create agent, get env_id
      2.  Unauthenticated GET → 401/403
      3.  Other user GET → 403 (not enough permissions)
      4.  Other user PATCH → 403
      5.  Other user DELETE → 403
      6.  Non-existent env GET → 404
      7.  Non-existent env PATCH → 404
      8.  Non-existent env DELETE → 404
    """
    # ── Phase 1: Create agent and get env_id ─────────────────────────────
    agent = create_agent_via_api(client, superuser_token_headers)
    agent_id = agent["id"]

    result = list_environments(client, superuser_token_headers, agent_id)
    env_id = result["data"][0]["id"]

    # ── Phase 2: Unauthenticated GET → 401/403 ────────────────────────────
    r = client.get(f"{_BASE}/{env_id}")
    assert r.status_code in (401, 403)

    # ── Phase 3–5: Other user → 403 on GET, PATCH, DELETE ────────────────
    other_user = create_random_user(client)
    other_headers = user_authentication_headers(
        client=client,
        email=other_user["email"],
        password=other_user["_password"],
    )

    r = client.get(f"{_BASE}/{env_id}", headers=other_headers)
    assert r.status_code == 403

    r = client.patch(
        f"{_BASE}/{env_id}",
        headers=other_headers,
        json={"instance_name": "Hacked"},
    )
    assert r.status_code == 403

    r = client.delete(f"{_BASE}/{env_id}", headers=other_headers)
    assert r.status_code == 403

    # Owner's environment is still intact
    get_environment(client, superuser_token_headers, env_id)

    # ── Phase 6–8: Non-existent ID → 404 ─────────────────────────────────
    ghost = str(uuid.uuid4())

    r = client.get(f"{_BASE}/{ghost}", headers=superuser_token_headers)
    assert r.status_code == 404

    r = client.patch(
        f"{_BASE}/{ghost}",
        headers=superuser_token_headers,
        json={"instance_name": "Ghost"},
    )
    assert r.status_code == 404

    r = client.delete(f"{_BASE}/{ghost}", headers=superuser_token_headers)
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# Scenario 5: Default field values
# ---------------------------------------------------------------------------

def test_environment_default_values(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    Verify default field values on the auto-created environment:
      1.  Create agent
      2.  List → get auto-created environment
      3.  Verify: env_version="1.0.0", type="docker",
          use_default_ai_credentials=True,
          conversation_ai_credential_id=None,
          building_ai_credential_id=None,
          status_message is None or str,
          last_health_check=None
    """
    # ── Phase 1: Create agent ─────────────────────────────────────────────
    agent = create_agent_via_api(client, superuser_token_headers)
    agent_id = agent["id"]

    # ── Phase 2: List → get auto-created environment ──────────────────────
    result = list_environments(client, superuser_token_headers, agent_id)
    assert result["count"] == 1
    env = result["data"][0]
    env_id = env["id"]

    # ── Phase 3: Verify defaults ──────────────────────────────────────────
    fetched = get_environment(client, superuser_token_headers, env_id)

    assert fetched["env_version"] == "1.0.0"
    assert fetched["type"] == "docker"
    assert fetched["use_default_ai_credentials"] is True
    assert fetched["conversation_ai_credential_id"] is None
    assert fetched["building_ai_credential_id"] is None
    assert fetched["last_health_check"] is None

    # status_message may be None or a string — must not be absent
    assert "status_message" in fetched
    assert fetched["status_message"] is None or isinstance(fetched["status_message"], str)


# ---------------------------------------------------------------------------
# Scenario 6: Exception hierarchy and 403 permission denied
# ---------------------------------------------------------------------------

def test_environment_permission_denied_returns_403(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    Permission denied on environment endpoints returns 403, not 400.

    Verifies the EnvironmentPermissionDeniedError status code change across
    all endpoints that perform ownership checks.
    """
    # ── Setup: Create agent and get env_id ───────────────────────────────
    agent = create_agent_via_api(client, superuser_token_headers)
    agent_id = agent["id"]

    result = list_environments(client, superuser_token_headers, agent_id)
    env_id = result["data"][0]["id"]

    # Create a second user who does not own the agent
    other_user = create_random_user(client)
    other_headers = user_authentication_headers(
        client=client,
        email=other_user["email"],
        password=other_user["_password"],
    )

    # ── Verify 403 on all read/write environment endpoints ────────────────
    r = client.get(f"{_BASE}/{env_id}", headers=other_headers)
    assert r.status_code == 403
    assert "Not enough permissions" in r.json().get("detail", "")

    r = client.patch(
        f"{_BASE}/{env_id}",
        headers=other_headers,
        json={"instance_name": "Hacked"},
    )
    assert r.status_code == 403

    r = client.delete(f"{_BASE}/{env_id}", headers=other_headers)
    assert r.status_code == 403

    r = client.post(f"{_BASE}/{env_id}/start", headers=other_headers)
    assert r.status_code == 403

    r = client.post(f"{_BASE}/{env_id}/stop", headers=other_headers)
    assert r.status_code == 403

    r = client.post(f"{_BASE}/{env_id}/suspend", headers=other_headers)
    assert r.status_code == 403

    r = client.post(f"{_BASE}/{env_id}/restart", headers=other_headers)
    assert r.status_code == 403

    r = client.post(f"{_BASE}/{env_id}/rebuild", headers=other_headers)
    assert r.status_code == 403

    r = client.get(f"{_BASE}/{env_id}/status", headers=other_headers)
    assert r.status_code == 403

    r = client.get(f"{_BASE}/{env_id}/health", headers=other_headers)
    assert r.status_code == 403

    r = client.get(f"{_BASE}/{env_id}/logs", headers=other_headers)
    assert r.status_code == 403

    # ── Verify owner (superuser) can still access the environment ─────────
    r = client.get(f"{_BASE}/{env_id}", headers=superuser_token_headers)
    assert r.status_code == 200


# Unit test for the AgentEnvironmentError exception hierarchy (status codes +
# default messages) lives in tests/unit/test_environment_exceptions.py. The
# 403/404 HTTP behavior these map to is covered by the ownership scenarios above.


# ---------------------------------------------------------------------------
# Scenario: manual start / restart / rebuild refresh last_activity_at
# ---------------------------------------------------------------------------


def _make_env_idle(db: Session, env_id: str) -> None:
    """Set last_activity_at far in the past (beyond the idle-suspend window)."""
    env = db.get(AgentEnvironment, uuid.UUID(env_id))
    env.last_activity_at = datetime.now(UTC) - timedelta(hours=9)
    db.add(env)
    db.flush()


def _last_activity_age(db: Session, env_id: str) -> timedelta:
    db.expire_all()
    env = db.get(AgentEnvironment, uuid.UUID(env_id))
    last = env.last_activity_at
    if last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    return datetime.now(UTC) - last


def test_manual_start_restart_rebuild_refresh_last_activity(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
) -> None:
    """
    An owner start / restart / rebuild that leaves the env running sets
    last_activity_at to now, so the idle-suspend check does not suspend the
    env right after a manual start. (Admin bulk/single rebuild goes through the
    same EnvironmentService.rebuild_environment.)
    """
    agent = create_agent_via_api(client, superuser_token_headers)
    drain_tasks()
    env_id = list_environments(client, superuser_token_headers, agent["id"])["data"][0]["id"]

    for action in ("start", "restart", "rebuild"):
        _make_env_idle(db, env_id)
        r = client.post(f"{_BASE}/{env_id}/{action}", headers=superuser_token_headers)
        assert r.status_code == 200, f"{action} failed: {r.text}"
        drain_tasks()
        env = get_environment(client, superuser_token_headers, env_id)
        assert env["status"] == "running", f"{action} left status {env['status']}"
        assert _last_activity_age(db, env_id) < timedelta(minutes=2), action


def test_delete_keeps_the_environment_when_its_container_survives(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    1. The container cannot be removed → 503, row kept as ``error``, folder kept,
       still the agent's active environment
    2. The agent's delete still goes through and leaves the folder
    3. The discard it left to the background fails too and is repeated until
       Docker is back
    """
    lm = patch_environment_adapter
    agent = create_agent_via_api(client, superuser_token_headers)
    drain_tasks()
    env = list_environments(client, superuser_token_headers, agent["id"])["data"][0]
    folder = lm.instances_dir / env["id"]
    assert folder.exists()

    # ── Phase 1: environment delete fails and keeps everything ────────────
    docker_is_down = AsyncMock(side_effect=RuntimeError("Docker is down"))
    with patch.object(lm._test_adapter, "delete", docker_is_down):
        r = client.delete(f"{_BASE}/{env['id']}", headers=superuser_token_headers)
        assert r.status_code == 503, r.text
        assert "Docker is down" in r.json()["detail"]
        kept = get_environment(client, superuser_token_headers, env["id"])
        assert kept["status"] == "error"
        assert folder.exists()
        owner = client.get(
            f"{settings.API_V1_STR}/agents/{agent['id']}", headers=superuser_token_headers
        )
        assert owner.json()["active_environment_id"] == env["id"]

        # ── Phase 2: agent delete continues ───────────────────────────────
        r = client.delete(
            f"{settings.API_V1_STR}/agents/{agent['id']}", headers=superuser_token_headers
        )
        assert r.status_code == 200, r.text
    r = client.get(f"{_BASE}/{env['id']}", headers=superuser_token_headers)
    assert r.status_code == 404
    assert folder.exists()

    # ── Phase 3: Docker comes back after two more attempts ────────────────
    flaky = AsyncMock(side_effect=[RuntimeError("down"), RuntimeError("down"), True])
    with (
        patch.object(lm._test_adapter, "delete", flaky),
        patch.object(environment_service, "DISCARD_RETRY_DELAYS_SECONDS", (0, 0)),
    ):
        drain_tasks()
    assert flaky.await_count == 3
    assert not folder.exists()


def test_discard_gives_up_with_an_error_naming_the_container(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    lm = patch_environment_adapter
    agent = create_agent_via_api(client, superuser_token_headers)
    drain_tasks()
    env_id = list_environments(client, superuser_token_headers, agent["id"])["data"][0]["id"]

    docker_is_down = AsyncMock(side_effect=RuntimeError("Docker is down"))
    with (
        patch.object(lm._test_adapter, "delete", docker_is_down),
        patch.object(environment_service, "DISCARD_RETRY_DELAYS_SECONDS", (0, 0)),
        patch.object(environment_service.logger, "error") as log_error,
    ):
        r = client.delete(
            f"{settings.API_V1_STR}/agents/{agent['id']}", headers=superuser_token_headers
        )
        assert r.status_code == 200, r.text
        drain_tasks()
    assert docker_is_down.await_count == 4  # agent delete, discard, two retries
    log_error.assert_called_once()
    assert env_id in str(log_error.call_args)


def test_rebuild_end_states(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
    db: Session,
) -> None:
    """A rebuild restores the state it found; ``suspended`` does not become ``stopped``."""
    adapter = patch_environment_adapter._test_adapter
    agent = create_agent_via_api(client, superuser_token_headers)
    drain_tasks()
    env_id = list_environments(client, superuser_token_headers, agent["id"])["data"][0]["id"]

    for before, after in (
        ("running", "running"),
        ("suspended", "suspended"),
        ("error", "stopped"),
        ("stopped", "stopped"),
    ):
        adapter._status = "running" if before == "running" else "stopped"
        set_environment_status(db, env_id, before)
        starts = adapter.start_calls
        r = client.post(f"{_BASE}/{env_id}/rebuild", headers=superuser_token_headers)
        assert r.status_code == 200, r.text
        assert get_environment(client, superuser_token_headers, env_id)["status"] == after
        assert adapter.start_calls - starts == (before == "running")


def test_user_operations_on_an_environment_being_created(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """Everything but delete answers 409 and changes nothing."""
    agent = create_agent_via_api(client, superuser_token_headers)
    drain_tasks()
    env_id = list_environments(client, superuser_token_headers, agent["id"])["data"][0]["id"]

    creating = {uuid.UUID(env_id): bring_up_lock.Holder("create")}
    with patch.dict(bring_up_lock._held, creating):
        for action in ("stop", "suspend", "restart", "rebuild"):
            r = client.post(f"{_BASE}/{env_id}/{action}", headers=superuser_token_headers)
            assert r.status_code == 409, f"{action}: {r.text}"
            assert (
                get_environment(client, superuser_token_headers, env_id)["status"]
                == "running"
            )
        delete_environment(client, superuser_token_headers, env_id)
    r = client.get(f"{_BASE}/{env_id}", headers=superuser_token_headers)
    assert r.status_code == 404


def test_agent_deleted_during_a_bundle_update_leaves_no_container(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    1. An update holds the environment; the agent's delete does not wait it out
    2. Once the update is over, the background discard removes the rest
    """
    lm = patch_environment_adapter
    agent = create_agent_via_api(client, superuser_token_headers)
    drain_tasks()
    env_id = list_environments(client, superuser_token_headers, agent["id"])["data"][0]["id"]
    folder = lm.instances_dir / env_id

    delete = AsyncMock()
    updating = {uuid.UUID(env_id): bring_up_lock.Holder("update")}
    with patch.object(lm._test_adapter, "delete", delete):
        with (
            patch.dict(bring_up_lock._held, updating),
            patch.object(bring_up_lock, "UNCANCELLABLE_WAIT_TIMEOUT_SECONDS", 0.01),
        ):
            r = client.delete(
                f"{settings.API_V1_STR}/agents/{agent['id']}",
                headers=superuser_token_headers,
            )
            assert r.status_code == 200, r.text
            delete.assert_not_awaited()
            assert folder.exists()

        drain_tasks()
        delete.assert_awaited_once()
    assert not folder.exists()


def test_activate_stops_the_old_environment_then_copies_under_the_new_ones_lock(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """Also: never two environment locks at once."""
    lm = patch_environment_adapter
    headers = superuser_token_headers
    agent = create_agent_via_api(client, headers)
    drain_tasks()
    old_id = list_environments(client, headers, agent["id"])["data"][0]["id"]
    new_id = create_environment(client, headers, agent["id"])["id"]
    drain_tasks()

    steps: list[tuple] = []

    def record(step: str) -> None:
        held = {str(env_id): h.kind for env_id, h in bring_up_lock._held.items()}
        steps.append((step, held, get_environment(client, headers, old_id)["status"]))

    async def copy(source_env, target_env) -> bool:
        assert (str(source_env.id), str(target_env.id)) == (old_id, new_id)
        record("copy")
        return True

    async def stop() -> bool:
        record("stop")
        return True

    with (
        patch.object(lm, "copy_workspace_between_environments", copy),
        patch.object(lm._test_adapter, "stop", stop),
    ):
        r = client.post(
            f"{settings.API_V1_STR}/agents/{agent['id']}/environments/{new_id}/activate",
            headers=headers,
        )
        assert r.status_code == 200, r.text
        drain_tasks()

    assert steps == [
        ("stop", {old_id: "stop"}, "stopped"),
        ("copy", {new_id: "start"}, "stopped"),
    ]
    old, new = (get_environment(client, headers, i) for i in (old_id, new_id))
    assert (old["status"], old["is_active"]) == ("stopped", False)
    assert (new["status"], new["is_active"]) == ("running", True)


def _agent_with_two_environments(client: TestClient, headers: dict) -> tuple[str, str, str]:
    """Returns (agent, active environment, other environment)."""
    agent = create_agent_via_api(client, headers)
    drain_tasks()
    active_id = list_environments(client, headers, agent["id"])["data"][0]["id"]
    other_id = create_environment(client, headers, agent["id"])["id"]
    drain_tasks()
    return agent["id"], active_id, other_id


@pytest.mark.parametrize("started_again", [False, True])
def test_stop_of_the_target_while_activate_stops_another_environment(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
    started_again: bool,
) -> None:
    """
    1. Activate stops the old environment; meanwhile the user stops the new one:
       it is not started
    2. It is the active one all the same, with the old one's workspace
    3. Started again by the user before that copy: the copy gets its own bring-up
    """
    lm, headers = patch_environment_adapter, superuser_token_headers
    adapter = lm._test_adapter
    agent_id, old_id, new_id = _agent_with_two_environments(client, headers)
    steps: list[str] = []

    async def stop() -> bool:
        steps.append("stop")
        if steps == ["stop"]:
            assert bring_up_lock.holder_kind(uuid.UUID(old_id)) == "stop"
            for action in ["stop"] + ["start"] * started_again:
                r = client.post(f"{_BASE}/{new_id}/{action}", headers=headers)
                assert r.status_code == 200, r.text
        return True

    async def start() -> bool:
        steps.append("start")
        return True

    async def copy(source_env, target_env) -> bool:
        assert (str(source_env.id), str(target_env.id)) == (old_id, new_id)
        assert list(bring_up_lock._held) == [target_env.id]
        steps.append("copy")
        return True

    activate_environment(client, headers, agent_id, new_id)
    with (
        patch.object(lm, "copy_workspace_between_environments", copy),
        patch.object(adapter, "stop", stop),
        patch.object(adapter, "start", start),
    ):
        drain_tasks()

    old, new = (get_environment(client, headers, i) for i in (old_id, new_id))
    if started_again:
        assert steps == ["stop", "stop", "start", "copy", "start"]
        assert (new["status"], new["is_active"]) == ("running", True)
    else:
        assert steps == ["stop", "stop", "copy"]
        assert (new["status"], new["is_active"]) == ("stopped", True)
    assert (old["status"], old["is_active"]) == ("stopped", False)


def test_activate_copies_a_workspace_only_for_a_switch(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
    db: Session,
) -> None:
    """
    1. Waking the active environment (webapp, Agent API) copies nothing over it
    2. A switch that fails to start is still copied when it is repeated
    3. So is the way back, though the old environment never lost its flag
    """
    lm, headers = patch_environment_adapter, superuser_token_headers
    agent_id, old_id, new_id = _agent_with_two_environments(client, headers)
    copies: list[tuple[str, str]] = []

    async def copy(source_env, target_env) -> bool:
        copies.append((str(source_env.id), str(target_env.id)))
        return True

    def activate(env_id: str) -> str:
        activate_environment(client, headers, agent_id, env_id)
        drain_tasks()
        return get_environment(client, headers, env_id)["status"]

    with patch.object(lm, "copy_workspace_between_environments", copy):
        # ── Phase 1: wake ─────────────────────────────────────────────────
        set_environment_status(db, old_id, "suspended")
        assert activate(old_id) == "running"
        assert copies == []

        # ── Phase 2: failed switch, repeated ──────────────────────────────
        set_environment_status(db, old_id, "suspended")
        broken = AsyncMock(side_effect=RuntimeError("no space left"))
        with patch.object(lm._test_adapter, "start", broken):
            assert activate(new_id) == "error"
            assert activate(new_id) == "error"
        assert copies == [(old_id, new_id)] * 2

        # ── Phase 3: back to the old one ──────────────────────────────────
        assert get_environment(client, headers, old_id)["is_active"] is True
        assert activate(old_id) == "running"
    assert copies[2:] == [(new_id, old_id)]


def test_activation_that_fails_after_the_start_keeps_the_running_status(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """Only the ``starting`` written by the request itself may become ``error``."""
    headers = superuser_token_headers
    agent = create_agent_via_api(client, headers)
    drain_tasks()
    env_id = list_environments(client, headers, agent["id"])["data"][0]["id"]
    service = "app.services.environments.environment_service.EnvironmentService"

    for failing, expected in (("get_lifecycle_manager", "error"), (None, "running")):
        r = client.post(
            f"{settings.API_V1_STR}/agents/{agent['id']}/environments/{env_id}/activate",
            headers=headers,
        )
        assert r.status_code == 200, r.text
        if failing:
            with patch(f"{service}.{failing}", side_effect=RuntimeError("boom")):
                drain_tasks()
        else:
            # The second listing is the one that updates the active flags.
            with patch(
                f"{service}.list_agent_environments", side_effect=[[], RuntimeError("boom")]
            ):
                drain_tasks()
        assert get_environment(client, headers, env_id)["status"] == expected


def test_creation_holds_the_lock_and_reuses_a_start_that_waited_for_it(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    1. The template copy runs under the ``create`` lock
    2. Another request starts the environment before the build's own auto-start:
       the container starts once, and the environment still becomes the active one
    """
    lm = patch_environment_adapter
    headers = superuser_token_headers
    agent = create_agent_via_api(client, headers)
    env_id = list_environments(client, headers, agent["id"])["data"][0]["id"]
    real_copy, real_start = lm._copy_template, lm.start_environment
    kinds: list = []

    async def copy_template(*args) -> None:
        kinds.append(bring_up_lock.holder_kind(uuid.UUID(env_id)))
        await real_copy(*args)

    async def start(*args, **kwargs) -> bool:
        kinds.append(bring_up_lock.holder_kind(uuid.UUID(env_id)))
        await real_start(*args)
        return await real_start(*args, **kwargs)

    starts = lm._test_adapter.start_calls
    with (
        patch.object(lm, "_copy_template", copy_template),
        patch.object(lm, "start_environment", start),
    ):
        drain_tasks()

    assert kinds == ["create", None]
    assert lm._test_adapter.start_calls == starts + 1
    env = get_environment(client, headers, env_id)
    assert (env["status"], env["is_active"]) == ("running", True)
