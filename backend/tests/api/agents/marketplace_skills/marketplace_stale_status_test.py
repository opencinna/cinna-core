"""Marketplace sync status and stale repair (T10).

Plan: docs/plans/plugin_credential_slots_plan.md §4. Create schedules a sync
and the row goes ``syncing`` then ``connected`` / ``error``. A status no live
sync will finish is repaired on read: ``syncing`` older than 15 minutes and a
never-synced ``pending`` older than 2 minutes become ``error``. Sync is allowed
from every status. Git is stubbed; ageing a row uses the documented DB seam
``age_marketplace_status`` (real time cannot pass in a test).

Scenarios:
  1. Create schedules the first sync; the row ends ``connected``.
  2. Create-time sync failure ends ``error`` with a message.
  3. Stale ``syncing`` becomes ``error`` on GET row and list; a fresh one stays.
  4. Never-synced ``pending`` becomes ``error`` after 2 minutes, not before.
  5. Sync works from ``error`` (and from a repaired row).
  6. A missing branch names the branch in the row's message.
"""
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from app.services.knowledge.git_operations import GitOperationError
from tests.utils.llm_plugin import (
    age_marketplace_status,
    claude_repo,
    create_marketplace,
    get_marketplace,
    stubbed_clone,
    sync_marketplace,
)

LIST = f"{settings.API_V1_STR}/llm-plugins/marketplaces"
CLONE = "app.services.plugins.llm_plugin_service.clone_repository"
NO_PLUGINS = claude_repo([])


def _listed(client, headers, marketplace_id: str) -> dict:
    r = client.get(LIST, headers=headers)
    assert r.status_code == 200, r.text
    rows = {row["id"]: row for row in r.json()["data"]}
    return rows[marketplace_id]


def test_create_schedules_sync_and_row_ends_connected(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    with stubbed_clone(NO_PLUGINS):
        created = create_marketplace(client, superuser_token_headers, run_initial_sync=True)

    assert created["status"] in ("syncing", "pending", "connected")
    row = get_marketplace(client, superuser_token_headers, created["id"])
    assert row["status"] == "connected"
    assert row["last_sync_at"] is not None


def test_create_time_sync_failure_ends_error_with_message(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    with patch(CLONE, side_effect=GitOperationError("fatal: unable to access the repo")):
        created = create_marketplace(client, superuser_token_headers, run_initial_sync=True)

    row = get_marketplace(client, superuser_token_headers, created["id"])
    assert row["status"] == "error"
    assert row["status_message"]


def test_stale_syncing_becomes_error_on_get_and_list(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    created = create_marketplace(client, superuser_token_headers)
    age_marketplace_status(db, created["id"], status="syncing", sync_started_ago_minutes=16)

    row = get_marketplace(client, superuser_token_headers, created["id"])

    assert row["status"] == "error"
    assert "did not finish" in row["status_message"]
    assert "Sync again" in row["status_message"]

    other = create_marketplace(client, superuser_token_headers, url="https://example.com/b.git")
    age_marketplace_status(db, other["id"], status="syncing", sync_started_ago_minutes=60)
    listed = _listed(client, superuser_token_headers, other["id"])
    assert listed["status"] == "error"


def test_recent_syncing_is_left_alone(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    created = create_marketplace(client, superuser_token_headers)
    age_marketplace_status(db, created["id"], status="syncing", sync_started_ago_minutes=5)

    row = get_marketplace(client, superuser_token_headers, created["id"])

    assert row["status"] == "syncing"
    assert _listed(client, superuser_token_headers, created["id"])["status"] == "syncing"


def test_synced_row_with_an_old_sync_start_is_left_alone(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    created = create_marketplace(client, superuser_token_headers)
    sync_marketplace(client, superuser_token_headers, created["id"], populate=NO_PLUGINS)
    age_marketplace_status(db, created["id"], status="connected", sync_started_ago_minutes=60)

    row = get_marketplace(client, superuser_token_headers, created["id"])

    assert row["status"] == "connected"
    assert _listed(client, superuser_token_headers, created["id"])["status"] == "connected"


def test_never_synced_pending_becomes_error_after_two_minutes(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    created = create_marketplace(client, superuser_token_headers)
    age_marketplace_status(db, created["id"], status="pending",
                           created_ago_minutes=1, clear_sync_markers=True)
    assert get_marketplace(client, superuser_token_headers, created["id"])["status"] == "pending"

    age_marketplace_status(db, created["id"], status="pending",
                           created_ago_minutes=3, clear_sync_markers=True)
    row = get_marketplace(client, superuser_token_headers, created["id"])

    assert row["status"] == "error"
    assert row["status_message"] == "This marketplace was never synced. Press Sync."


def test_sync_from_error_after_repair_reaches_connected(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    created = create_marketplace(client, superuser_token_headers)
    age_marketplace_status(db, created["id"], status="pending",
                           created_ago_minutes=10, clear_sync_markers=True)
    assert get_marketplace(client, superuser_token_headers, created["id"])["status"] == "error"

    synced = sync_marketplace(client, superuser_token_headers, created["id"], populate=NO_PLUGINS)

    assert synced["status"] == "connected"
    assert get_marketplace(client, superuser_token_headers, created["id"])["status"] == "connected"


def test_sync_from_a_stuck_syncing_status_works(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    created = create_marketplace(client, superuser_token_headers)
    age_marketplace_status(db, created["id"], status="syncing", sync_started_ago_minutes=2)

    synced = sync_marketplace(client, superuser_token_headers, created["id"], populate=NO_PLUGINS)

    assert synced["status"] == "connected"


def test_missing_branch_message_names_the_branch(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    created = create_marketplace(client, superuser_token_headers)
    err = GitOperationError("fatal: Remote branch main not found in upstream origin")

    with patch(CLONE, side_effect=err):
        r = client.post(f"{LIST}/{created['id']}/sync", headers=superuser_token_headers)

    assert r.status_code >= 400
    row = get_marketplace(client, superuser_token_headers, created["id"])
    assert row["status"] == "error"
    assert "Branch 'main' does not exist" in row["status_message"]
    assert "Check connection" in row["status_message"]
