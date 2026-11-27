"""Per-key verbs that mint now, the ``access`` column, and the mint claim.

``/admin/ai-credentials/keys`` — what this file covers on top of
``admin_ai_keys_test.py``:

* **Rotate and Retry start the mint immediately** (a background task the
  test drains inside the provider stub) and answer ``{message,
  membership_ids}``. Rotate takes an optional ``{"chat_only": bool}`` that
  decides what the *replacement* key is, validated against the Provider type
  and forgotten once that key exists.
* **``access`` is read off each key's own ref**, never off the Provider's
  current setting — including refs written before the field existed.
* **An interactive failure settles ``failed`` at once** (the admin is
  watching and should see Retry); a scheduler failure keeps backing off.
* **No double mint.** The claim is a compare-and-set; a live ``minting`` row
  is left alone by converge, a stale one is re-claimed, and an immediate
  mint that finds its row already settled does nothing.

Plan: ``docs/plans/ai_provider_key_provisioning_plan.md`` §6, §8, §11.
"""
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from tests.utils.ai_provider import stub_minting_providers
from tests.utils.background_tasks import drain_tasks
from tests.utils.fixtures import (
    BACKGROUND_TASK_TARGETS_FULL,
    patched_background_tasks,
    patched_create_sessions,
)
from tests.utils.key_provisioning import (
    claim_membership_twice,
    converge_keys,
    make_membership_due,
    mark_membership_minting,
    membership_id_for,
    overwrite_external_key_ref,
)
from tests.utils.managed_ai_credential import (
    KEYS_BASE,
    PROVIDER_BASE,
    ai_key_row,
    configure_minted_record,
    connect_minted_provider,
    connect_openrouter_provider,
    grant_provider,
    list_ai_keys,
)
from tests.utils.user import create_random_user_with_headers

NEEDS_AGENT_STUBS = False
NEEDS_DEFAULT_CREDENTIALS = False


@pytest.fixture(autouse=True)
def background_and_sessions(db: Session):
    """Collect immediate mints and revokes so they run inside a stub."""
    with patched_create_sessions(db), patched_background_tasks(
        BACKGROUND_TASK_TARGETS_FULL
    ):
        yield


# ── Helpers ─────────────────────────────────────────────────────────────────


def _new_user(client: TestClient) -> dict:
    user, headers = create_random_user_with_headers(client)
    user["headers"] = headers
    return user


def _rotate(
    client: TestClient,
    headers: dict[str, str],
    membership_id: str,
    body: dict | None = None,
):
    if body is None:
        return client.post(f"{KEYS_BASE}/{membership_id}/rotate", headers=headers)
    return client.post(
        f"{KEYS_BASE}/{membership_id}/rotate", headers=headers, json=body
    )


def _granted_and_minted(
    client: TestClient, headers: dict[str, str], provider_id: str, user: dict
) -> str:
    """Grant one person and drain their mint; return the membership id."""
    with stub_minting_providers():
        result = grant_provider(client, headers, provider_id, [user["id"]])
        drain_tasks()
    membership_id = result["added"][0]["membership_id"]
    assert ai_key_row(client, headers, membership_id)["provisioning_status"] == (
        "provisioned"
    )
    return membership_id


# ── Rotate: the replacement key's access ────────────────────────────────────


def test_rotate_chooses_what_the_replacement_key_can_reach(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """
    1. A full-access Provider (``chat_only=false``) mints a full key.
    2. Rotate with ``{"chat_only": true}`` → the replacement is minted at once
       through the scoped sequence and reads ``chat_only``; the Provider's own
       setting is unchanged.
    3. Rotate with no body → follows the Provider again (full): the previous
       rotate's answer was for that one mint only.
    4. Rotate with ``{"chat_only": null}`` → same as no body.
    5. A body field the endpoint does not know is refused, not ignored.
    6. A row whose mint is in flight is a 409, whatever the body says.
    """
    headers = superuser_token_headers
    provider_id = connect_minted_provider(client, headers, chat_only=False)
    user = _new_user(client)

    # ── Phase 1: A full-access key ───────────────────────────────────────
    membership_id = _granted_and_minted(client, headers, provider_id, user)
    row = ai_key_row(client, headers, membership_id)
    assert row["access"] == "full"
    assert row["provider_chat_only"] is False

    # ── Phase 2: Rotate to chat-only ─────────────────────────────────────
    with stub_minting_providers() as (_probes, provisioning):
        response = _rotate(client, headers, membership_id, {"chat_only": True})
        assert response.status_code == 200, response.text
        assert response.json() == {
            "message": "Key rotation started",
            "membership_ids": [membership_id],
        }
        drain_tasks()
    provisioning.assert_revoked("svc_1")
    provisioning.assert_minted(1)
    assert len(provisioning.scoped_keys) == 1
    row = ai_key_row(client, headers, membership_id)
    assert row["provisioning_status"] == "provisioned"
    assert row["access"] == "chat_only"
    assert row["provider_chat_only"] is False
    provider = client.get(f"{PROVIDER_BASE}/{provider_id}", headers=headers)
    assert provider.json()["chat_only"] is False

    # ── Phase 3: No body follows the Provider ────────────────────────────
    with stub_minting_providers() as (_probes, provisioning):
        response = _rotate(client, headers, membership_id)
        assert response.status_code == 200, response.text
        drain_tasks()
    provisioning.assert_minted(1)
    assert provisioning.scoped_keys == []
    assert ai_key_row(client, headers, membership_id)["access"] == "full"

    # ── Phase 4: An explicit null is the same as no body ─────────────────
    with stub_minting_providers() as (_probes, provisioning):
        response = _rotate(client, headers, membership_id, {"chat_only": None})
        assert response.status_code == 200, response.text
        drain_tasks()
    assert provisioning.scoped_keys == []
    assert ai_key_row(client, headers, membership_id)["access"] == "full"

    # ── Phase 5: Unknown field ───────────────────────────────────────────
    response = _rotate(client, headers, membership_id, {"chatOnly": True})
    assert response.status_code == 422, response.text

    # ── Phase 6: In flight → 409 ─────────────────────────────────────────
    mark_membership_minting(db, user["id"])
    response = _rotate(client, headers, membership_id, {"chat_only": True})
    assert response.status_code == 409, response.text


def test_rotate_refuses_an_access_the_provider_cannot_give(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. ``chat_only: false`` on an OpenRouter key → 400, and the key is left
       exactly as it was (no revoke, still provisioned).
    2. ``chat_only: true`` on a fixed-key Provider's member → 400 (a shared
       key is replaced on the Provider, not per person).
    """
    headers = superuser_token_headers

    # ── Phase 1: OpenRouter cannot mint full access ──────────────────────
    provider = connect_openrouter_provider(client, headers)
    user = _new_user(client)
    membership_id = _granted_and_minted(client, headers, provider["id"], user)
    with stub_minting_providers() as (_probes, provisioning):
        response = _rotate(client, headers, membership_id, {"chat_only": False})
        assert response.status_code == 400, response.text
        assert "can only call models" in str(response.json()["detail"])
        drain_tasks()
    assert provisioning.calls == []
    row = ai_key_row(client, headers, membership_id)
    assert row["provisioning_status"] == "provisioned"
    assert row["key_reference"] == "hash_1"

    # ── Phase 2: A fixed-key member's key is shared ──────────────────────
    created = client.post(
        f"{PROVIDER_BASE}/",
        headers=headers,
        json={
            "name": "Shared anthropic",
            "kind": "fixed_key",
            "type": "anthropic",
            "secret": "sk-ant-shared-not-real",
        },
    )
    assert created.status_code == 200, created.text
    member = _new_user(client)
    granted = grant_provider(client, headers, created.json()["id"], [member["id"]])
    fixed_membership = granted["added"][0]["membership_id"]
    response = _rotate(client, headers, fixed_membership, {"chat_only": True})
    assert response.status_code == 400, response.text
    assert "shared" in str(response.json()["detail"])


# ── The access column ───────────────────────────────────────────────────────


def test_access_is_read_off_each_keys_own_ref(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """
    1. A legacy ref (no ``access``, ``scopes_granted: null``) reads ``full``.
    2. A legacy ref with a non-empty ``scopes_granted`` reads ``chat_only``.
    3. Turning the Provider's ``chat_only`` on changes ``provider_chat_only``
       on the row and nothing about the existing key's ``access`` (D4).
    4. The ``membership_id`` filter returns only the named per-user rows —
       never shared rows, never other members.
    """
    headers = superuser_token_headers
    provider_id = connect_minted_provider(client, headers, chat_only=False)
    user, other = _new_user(client), _new_user(client)
    membership_id = _granted_and_minted(client, headers, provider_id, user)
    _granted_and_minted(client, headers, provider_id, other)

    # ── Phase 1: Legacy full-access ref ──────────────────────────────────
    overwrite_external_key_ref(
        db,
        user["id"],
        {
            "project_id": "proj_test",
            "service_account_id": "svc_legacy",
            "api_key_id": "key_legacy",
            "scopes_requested": [],
            "scopes_granted": None,
        },
    )
    row = ai_key_row(client, headers, membership_id)
    assert row["access"] == "full"
    assert row["key_reference"] == "proj_test · svc_legacy"

    # ── Phase 2: Legacy ref that recorded granted scopes ─────────────────
    overwrite_external_key_ref(
        db,
        user["id"],
        {
            "project_id": "proj_test",
            "service_account_id": "svc_legacy",
            "scopes_requested": ["api.model.read"],
            "scopes_granted": ["api.model.read"],
        },
    )
    assert ai_key_row(client, headers, membership_id)["access"] == "chat_only"

    # ── Phase 3: Provider flag is not the key's access ───────────────────
    overwrite_external_key_ref(
        db,
        user["id"],
        {"project_id": "proj_test", "service_account_id": "svc_legacy"},
    )
    flipped = client.patch(
        f"{PROVIDER_BASE}/{provider_id}", headers=headers, json={"chat_only": True}
    )
    assert flipped.status_code == 200, flipped.text
    row = ai_key_row(client, headers, membership_id)
    assert row["provider_chat_only"] is True
    assert row["access"] == "full"

    # ── Phase 4: The filter ──────────────────────────────────────────────
    shared = client.post(
        f"{PROVIDER_BASE}/",
        headers=headers,
        json={
            "name": "Shared anthropic",
            "kind": "fixed_key",
            "type": "anthropic",
            "secret": "sk-ant-shared-not-real",
        },
    )
    assert shared.status_code == 200, shared.text
    grant_provider(client, headers, shared.json()["id"], [other["id"]])
    everything = list_ai_keys(client, headers)
    assert any(row["kind"] == "shared" for row in everything["data"])
    page = list_ai_keys(client, headers, membership_id=[membership_id])
    assert [row["membership_id"] for row in page["data"]] == [membership_id]
    assert page["count"] == 1


# ── Interactive vs scheduled failures ───────────────────────────────────────


def test_an_interactive_failure_is_final_and_a_scheduled_one_backs_off(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """
    1. Grant (interactive) into an uncapped project → ``failed`` at once after
       one attempt, reason ``project_not_capped``.
    2. The same failure reached by the converge pass (a member added by the
       reconcile, which does not mint now) → back to ``pending`` with the
       reason, attempts counted, to be retried later.
    3. Retry the failed one with the project capped → minted at once.
    4. Retry on a row that is not ``failed`` → 400.
    """
    headers = superuser_token_headers
    provider_id = connect_minted_provider(client, headers)
    granted_user, reconciled_user = _new_user(client), _new_user(client)

    # ── Phase 1: Interactive ─────────────────────────────────────────────
    with stub_minting_providers(spend_limit_absent=True) as (_p, provisioning):
        result = grant_provider(client, headers, provider_id, [granted_user["id"]])
        drain_tasks()
    provisioning.assert_minted(0)
    granted_membership = result["added"][0]["membership_id"]
    row = ai_key_row(client, headers, granted_membership)
    assert row["provisioning_status"] == "failed"
    assert row["provision_error"] == "project_not_capped"
    assert row["provision_attempts"] == 1

    # ── Phase 2: Scheduler ───────────────────────────────────────────────
    configure_minted_record(
        client,
        headers,
        provider_id=provider_id,
        target_user_ids=[granted_user["id"], reconciled_user["id"]],
    )
    reconciled_membership = membership_id_for(db, reconciled_user["id"])
    with stub_minting_providers(spend_limit_absent=True):
        drain_tasks()  # the reconcile started nothing
        report = converge_keys(db)
    assert report.attempted == 1, report
    row = ai_key_row(client, headers, reconciled_membership)
    assert row["provisioning_status"] == "pending"
    assert row["provision_error"] == "project_not_capped"
    assert row["provision_attempts"] == 1
    # The interactive failure was not picked up by converge.
    assert ai_key_row(client, headers, granted_membership)[
        "provisioning_status"
    ] == "failed"

    # ── Phase 3: Retry mints at once ─────────────────────────────────────
    with stub_minting_providers() as (_p, provisioning):
        response = client.post(
            f"{KEYS_BASE}/{granted_membership}/retry", headers=headers
        )
        assert response.status_code == 200, response.text
        assert response.json()["membership_ids"] == [granted_membership]
        drain_tasks()
    provisioning.assert_minted(1)
    row = ai_key_row(client, headers, granted_membership)
    assert row["provisioning_status"] == "provisioned"
    assert row["provision_error"] is None

    # ── Phase 4: Retry is for failed rows only ───────────────────────────
    response = client.post(f"{KEYS_BASE}/{granted_membership}/retry", headers=headers)
    assert response.status_code == 400, response.text


# ── No double mint ──────────────────────────────────────────────────────────


def test_one_row_is_minted_once_whoever_gets_there_first(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """
    1. A live ``minting`` claim (an immediate mint in progress) is left alone
       by converge: nothing attempted, nothing minted.
    2. The same claim gone stale (a process that died mid-mint) is re-claimed
       by converge and minted.
    3. Two claims on one pending row: exactly one wins.
    4. Converge settles a granted row before its immediate mint runs → the
       immediate mint finds it no longer pending and mints nothing more.
    """
    headers = superuser_token_headers
    provider_id = connect_minted_provider(client, headers)
    live, stale, contested, raced = (_new_user(client) for _ in range(4))
    configure_minted_record(
        client,
        headers,
        provider_id=provider_id,
        target_user_ids=[live["id"], stale["id"], contested["id"]],
    )

    # ── Phase 1: A live claim is not converge's to take ──────────────────
    mark_membership_minting(db, live["id"])
    mark_membership_minting(db, stale["id"], stale=True)
    mark_membership_minting(db, contested["id"])
    with stub_minting_providers() as (_p, provisioning):
        report = converge_keys(db)

    # ── Phase 2: … a stale one is ────────────────────────────────────────
    assert report.attempted == 1, report
    provisioning.assert_minted(1)
    assert ai_key_row(client, headers, membership_id_for(db, live["id"]))[
        "provisioning_status"
    ] == "minting"
    assert ai_key_row(client, headers, membership_id_for(db, stale["id"]))[
        "provisioning_status"
    ] == "provisioned"

    # ── Phase 3: Compare-and-set on a pending row ────────────────────────
    configure_minted_record(
        client,
        headers,
        provider_id=provider_id,
        target_user_ids=[live["id"], stale["id"], contested["id"], raced["id"]],
    )
    make_membership_due(db, raced["id"])
    assert claim_membership_twice(db, raced["id"]) == (True, False)

    # ── Phase 4: Converge first, then the immediate mint ─────────────────
    late = _new_user(client)
    with stub_minting_providers() as (_p, provisioning):
        result = grant_provider(client, headers, provider_id, [late["id"]])
        late_membership = result["added"][0]["membership_id"]
        converge_keys(db)
        assert ai_key_row(client, headers, late_membership)[
            "provisioning_status"
        ] == "provisioned"
        drain_tasks()
    # Converge minted ``late``; the immediate mint found nothing pending.
    # (``raced`` is a live claim from phase 3 and is not touched either.)
    provisioning.assert_minted(1)
    assert ai_key_row(client, headers, late_membership)[
        "provisioning_status"
    ] == "provisioned"
