"""Provider ``chat_only``, the OpenRouter type, and the add-only grant.

``/admin/ai-providers`` — what this file covers on top of
``admin_ai_providers_test.py``:

* **``chat_only`` defaults are the service's, per type.** A Provider that can
  scope a key (OpenAI minted) is chat-only unless told otherwise; one that can
  do nothing else (OpenRouter) is forced on and refuses ``false``; a
  ``fixed_key`` Provider mints nothing and is always ``false``.
* **The adapter list is the server's one description of what can be
  connected.** OpenRouter is a Provider type writing ``openai_compatible``
  children; MiniMax stays listed for existing Providers but cannot be
  connected.
* **Grant adds people and never touches existing members** — a grant is not a
  retry. New members of a minted Provider start minting immediately; new
  members of a fixed-key one already hold their copy.

Vendor I/O: every mint is drained inside ``stub_minting_providers``.
Plan: ``docs/plans/ai_provider_key_provisioning_plan.md`` §4, §5, §7, §11.
"""
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from tests.utils.ai_provider import (
    captured_socket_events,
    key_provisioning_events,
    stub_minting_providers,
)
from tests.utils.background_tasks import drain_tasks
from tests.utils.fixtures import (
    BACKGROUND_TASK_TARGETS_FULL,
    patched_background_tasks,
    patched_create_sessions,
)
from tests.utils.managed_ai_credential import (
    OPENROUTER_MODEL,
    PROVIDER_BASE,
    ai_key_row,
    connect_minted_provider,
    connect_openrouter_provider,
    grant_provider,
    list_ai_keys,
)
from tests.utils.user import create_random_user_with_headers
from tests.utils.utils import random_lower_string

NEEDS_AGENT_STUBS = False
NEEDS_DEFAULT_CREDENTIALS = False

API = settings.API_V1_STR
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


@pytest.fixture(autouse=True)
def background_and_sessions(db: Session):
    """Collect the immediate mints a grant starts, so they run inside a stub."""
    with patched_create_sessions(db), patched_background_tasks(
        BACKGROUND_TASK_TARGETS_FULL
    ):
        yield


# ── Helpers ─────────────────────────────────────────────────────────────────


def _new_user(client: TestClient) -> dict:
    user, headers = create_random_user_with_headers(client)
    user["headers"] = headers
    return user


def _create(
    client: TestClient, headers: dict[str, str], **body: object
) -> "tuple[int, dict]":
    payload = {"name": f"Provider {random_lower_string()[:8]}", **body}
    response = client.post(f"{PROVIDER_BASE}/", headers=headers, json=payload)
    return response.status_code, response.json()


def _patch(
    client: TestClient, headers: dict[str, str], provider_id: str, **body: object
):
    return client.patch(f"{PROVIDER_BASE}/{provider_id}", headers=headers, json=body)


def _openai_minted(**extra: object) -> dict:
    return {
        "kind": "minted",
        "type": "openai",
        "secret": "sk-admin-not-a-real-secret",
        "config": {"project_id": "proj_test"},
        **extra,
    }


def _openrouter_minted(**extra: object) -> dict:
    return {
        "kind": "minted",
        "type": "openrouter",
        "secret": "sk-or-v1-management-not-real",
        "model": OPENROUTER_MODEL,
        **extra,
    }


def _own_credentials(client: TestClient, headers: dict[str, str]) -> list[dict]:
    response = client.get(f"{API}/ai-credentials/", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


# ── chat_only defaults ──────────────────────────────────────────────────────


def test_chat_only_defaults_follow_what_the_provider_type_can_do(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. OpenAI minted, ``chat_only`` omitted → ``true``; explicit ``false`` kept.
    2. Fixed key (any type) → ``false``, even when ``true`` is sent.
    3. OpenRouter → ``true``; explicit ``false`` → 400, nothing created.
    4. Edits: OpenAI can be switched off and on again; OpenRouter refuses
       ``false`` and stays ``true``.
    """
    headers = superuser_token_headers

    # ── Phase 1: OpenAI minted ───────────────────────────────────────────
    status, openai_default = _create(client, headers, **_openai_minted())
    assert status == 200, openai_default
    assert openai_default["chat_only"] is True
    status, openai_full = _create(
        client, headers, **_openai_minted(chat_only=False)
    )
    assert status == 200, openai_full
    assert openai_full["chat_only"] is False

    # ── Phase 2: Fixed key mints nothing ─────────────────────────────────
    for provider_type, secret in (
        ("anthropic", "sk-ant-not-real"),
        ("openai", "sk-proj-not-real"),
    ):
        status, fixed = _create(
            client,
            headers,
            kind="fixed_key",
            type=provider_type,
            secret=secret,
            chat_only=True,
        )
        assert status == 200, fixed
        assert fixed["chat_only"] is False, fixed

    # ── Phase 3: OpenRouter is forced on ─────────────────────────────────
    status, openrouter = _create(client, headers, **_openrouter_minted())
    assert status == 200, openrouter
    assert openrouter["chat_only"] is True
    before = len(client.get(f"{PROVIDER_BASE}/", headers=headers).json())
    status, refused = _create(
        client, headers, **_openrouter_minted(chat_only=False)
    )
    assert status == 400, refused
    assert "can only call models" in str(refused["detail"])
    after = len(client.get(f"{PROVIDER_BASE}/", headers=headers).json())
    assert after == before

    # ── Phase 4: Edits ───────────────────────────────────────────────────
    off = _patch(client, headers, openai_default["id"], chat_only=False)
    assert off.status_code == 200, off.text
    assert off.json()["chat_only"] is False
    on = _patch(client, headers, openai_default["id"], chat_only=True)
    assert on.status_code == 200, on.text
    assert on.json()["chat_only"] is True

    forced = _patch(client, headers, openrouter["id"], chat_only=False)
    assert forced.status_code == 400, forced.text
    still = client.get(f"{PROVIDER_BASE}/{openrouter['id']}", headers=headers)
    assert still.json()["chat_only"] is True


# ── The adapter list and what may be connected ─────────────────────────────


def test_the_adapter_list_offers_openrouter_and_closes_minimax(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. ``openrouter`` is listed: mints, chat-only forced, children
       ``openai_compatible``, base URL fixed, a per-key limit in its schema.
    2. OpenAI can scope but is not forced; Anthropic cannot scope.
    3. MiniMax is listed with ``connectable: false`` and a create is refused.
    4. OpenRouter refuses ``fixed_key``, a missing model, and a base URL other
       than its own; a limit sent without a reset period gets the default.
    5. A PATCH cannot re-point an OpenRouter Provider at another base URL;
       sending its own URL is accepted and changes nothing.
    """
    headers = superuser_token_headers
    response = client.get(f"{PROVIDER_BASE}/adapters", headers=headers)
    assert response.status_code == 200, response.text
    by_type = {row["type"]: row for row in response.json()["data"]}

    # ── Phase 1: OpenRouter ──────────────────────────────────────────────
    openrouter = by_type["openrouter"]
    assert openrouter["label"] == "OpenRouter"
    assert openrouter["credential_type"] == "openai_compatible"
    assert openrouter["supports_minting"] is True
    assert openrouter["supports_scoped_keys"] is True
    assert openrouter["scoped_keys_forced"] is True
    assert openrouter["connectable"] is True
    assert openrouter["fixed_base_url"] == OPENROUTER_BASE_URL
    assert openrouter["supports_fixed_key"] is False
    assert openrouter["requires_model"] is True
    fields = {f["name"]: f for f in openrouter["admin_config_schema"]["fields"]}
    assert fields["limit_usd"]["type"] == "number"
    assert fields["limit_usd"]["required"] is True
    assert fields["limit_reset"]["type"] == "select"
    assert fields["limit_usd"]["default"] == 10
    assert fields["limit_reset"]["default"] == "monthly"

    # ── Phase 2: Scoping per type ────────────────────────────────────────
    assert by_type["openai"]["supports_scoped_keys"] is True
    assert by_type["openai"]["scoped_keys_forced"] is False
    assert by_type["openai"]["fixed_base_url"] is None
    assert by_type["anthropic"]["supports_scoped_keys"] is False
    assert all(
        row["supports_fixed_key"] for t, row in by_type.items() if t != "openrouter"
    )
    assert by_type["openai_compatible"]["supports_minting"] is False
    for row in by_type.values():
        if row["type"] != "openrouter":
            assert row["credential_type"] == row["type"], row

    # ── Phase 3: MiniMax is closed to new connections ────────────────────
    assert by_type["minimax"]["connectable"] is False
    assert all(
        row["connectable"] for t, row in by_type.items() if t != "minimax"
    )
    status, refused = _create(
        client, headers, kind="fixed_key", type="minimax", secret="mm-not-real"
    )
    assert status == 400, refused
    assert "can no longer be connected" in str(refused["detail"])

    # ── Phase 4: OpenRouter create rules ─────────────────────────────────
    status, refused = _create(
        client,
        headers,
        kind="fixed_key",
        type="openrouter",
        secret="sk-or-v1-not-real",
        model=OPENROUTER_MODEL,
    )
    assert status == 400, refused
    assert "per-user keys" in str(refused["detail"])

    payload = _openrouter_minted()
    payload.pop("model")
    status, refused = _create(client, headers, **payload)
    assert status == 400, refused
    assert "needs a model" in str(refused["detail"])

    status, refused = _create(
        client,
        headers,
        **_openrouter_minted(base_url="https://example.invalid/v1"),
    )
    assert status == 400, refused
    assert "fixed" in str(refused["detail"])

    status, limited = _create(
        client, headers, **_openrouter_minted(config={"limit_usd": 5})
    )
    assert status == 200, limited
    assert limited["config"]["limit_usd"] == 5
    assert limited["config"]["limit_reset"] == "monthly"
    assert limited["base_url"] in (None, OPENROUTER_BASE_URL)

    # ── Phase 5: PATCH cannot move the base URL ──────────────────────────
    moved = client.patch(
        f"{PROVIDER_BASE}/{limited['id']}",
        headers=headers,
        json={"base_url": "https://example.invalid/v1"},
    )
    assert moved.status_code == 400, moved.text
    assert "fixed" in str(moved.json()["detail"])
    same = client.patch(
        f"{PROVIDER_BASE}/{limited['id']}",
        headers=headers,
        json={"base_url": OPENROUTER_BASE_URL},
    )
    assert same.status_code == 200, same.text
    assert same.json()["base_url"] in (None, OPENROUTER_BASE_URL)


# ── Grant ───────────────────────────────────────────────────────────────────


def test_grant_adds_new_people_and_leaves_existing_members_alone(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. Grant Ann; her chat-only mint fails at the vendor → ``failed``.
    2. Grant Ann, Ben and an inactive Cat together:
       - Ann is in ``already_members``, still ``failed`` — a grant is not a
         retry, so no second attempt is made for her;
       - Ben is ``added`` as ``pending`` and minted immediately on drain;
       - Cat is ``skipped``;
       - ``membership_ids`` lists Ben and Ann, so the UI can follow both.
    3. The admin receives ``ai_key_provisioning_updated`` for Ben only.
    4. Guards: a non-admin is refused, an unknown Provider is a 404, an empty
       list is a validation error.
    """
    headers = superuser_token_headers
    provider_id = connect_minted_provider(client, headers)
    ann, ben, cat = _new_user(client), _new_user(client), _new_user(client)
    deactivated = client.patch(
        f"{API}/users/{cat['id']}", headers=headers, json={"is_active": False}
    )
    assert deactivated.status_code == 200, deactivated.text

    # ── Phase 1: Ann's mint fails ────────────────────────────────────────
    with stub_minting_providers(scoped_key_status=500):
        first = grant_provider(client, headers, provider_id, [ann["id"]])
        drain_tasks()
    ann_membership = first["added"][0]["membership_id"]
    assert ai_key_row(client, headers, ann_membership)["provisioning_status"] == (
        "failed"
    )

    # ── Phase 2: Grant all three ─────────────────────────────────────────
    with stub_minting_providers() as (
        _probes,
        provisioning,
    ), captured_socket_events() as emitted:
        result = grant_provider(
            client, headers, provider_id, [ann["id"], ben["id"], cat["id"]]
        )
        assert provisioning.calls == []
        drain_tasks()

    assert result["provider_id"] == provider_id
    assert [m["user_id"] for m in result["already_members"]] == [ann["id"]]
    assert result["already_members"][0]["membership_id"] == ann_membership
    assert result["already_members"][0]["provisioning_status"] == "failed"
    assert [m["user_id"] for m in result["added"]] == [ben["id"]]
    assert result["added"][0]["provisioning_status"] == "pending"
    ben_membership = result["added"][0]["membership_id"]
    assert result["membership_ids"] == [ben_membership, ann_membership]
    assert [s["user_id"] for s in result["skipped"]] == [cat["id"]]
    assert result["skipped"][0]["reason"]

    # Exactly one mint — Ben's. Ann was not retried.
    provisioning.assert_minted(1)
    ann_row = ai_key_row(client, headers, ann_membership)
    assert ann_row["provisioning_status"] == "failed"
    assert ann_row["provision_error"] == "scoped_key_failed"
    ben_row = ai_key_row(client, headers, ben_membership)
    assert ben_row["provisioning_status"] == "provisioned"
    assert ben_row["access"] == "chat_only"
    assert len(_own_credentials(client, ben["headers"])) == 1

    # Both rows come back from one filtered list call, and nobody else's.
    followed = list_ai_keys(
        client, headers, membership_id=result["membership_ids"]
    )
    assert {row["membership_id"] for row in followed["data"]} == {
        ben_membership,
        ann_membership,
    }

    # ── Phase 3: Pushed for Ben, to the admin ────────────────────────────
    me = client.get(f"{API}/users/me", headers=headers).json()["id"]
    pushed = key_provisioning_events(emitted)
    assert {item["meta"]["membership_id"] for item in pushed} == {ben_membership}
    assert {item["room"] for item in pushed} == {f"user_{me}"}
    assert pushed[-1]["meta"]["status"] == "provisioned"

    # ── Phase 4: Guards ──────────────────────────────────────────────────
    refused = client.post(
        f"{PROVIDER_BASE}/{provider_id}/grant",
        headers=ben["headers"],
        json={"user_ids": [ben["id"]]},
    )
    assert refused.status_code == 403, refused.text
    missing = client.post(
        f"{PROVIDER_BASE}/{uuid.uuid4()}/grant",
        headers=headers,
        json={"user_ids": [ben["id"]]},
    )
    assert missing.status_code == 404, missing.text
    empty = client.post(
        f"{PROVIDER_BASE}/{provider_id}/grant", headers=headers, json={"user_ids": []}
    )
    assert empty.status_code == 422, empty.text


def test_a_fixed_key_grant_hands_out_copies_without_minting(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    A fixed-key Provider's grant writes each new member's child in the request:
    ``added`` come back ``not_applicable``, the people hold a credential before
    any drain, and nothing is minted (no vendor call even after draining).
    The keys list shows the record as one shared row with no ``access``.
    """
    headers = superuser_token_headers
    status, provider = _create(
        client, headers, kind="fixed_key", type="anthropic", secret="sk-ant-shared"
    )
    assert status == 200, provider
    users = [_new_user(client), _new_user(client)]

    with stub_minting_providers() as (_probes, provisioning):
        result = grant_provider(
            client, headers, provider["id"], [u["id"] for u in users]
        )
        for user in users:
            assert len(_own_credentials(client, user["headers"])) == 1
        drain_tasks()
    assert provisioning.calls == []

    assert {m["user_id"] for m in result["added"]} == {u["id"] for u in users}
    assert {m["provisioning_status"] for m in result["added"]} == {
        "not_applicable"
    }
    assert result["already_members"] == []

    shared = [
        row
        for row in list_ai_keys(client, headers)["data"]
        if row["provider_id"] == provider["id"]
    ]
    assert len(shared) == 1, shared
    assert shared[0]["kind"] == "shared"
    assert shared[0]["access"] is None
    assert shared[0]["provider_type"] == "anthropic"


def test_an_openrouter_grant_mints_through_the_provider_type(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """An ``openrouter`` Provider owns an ``openai_compatible`` credential; the
    mint must resolve the provisioner from the Provider row, never from the
    credential type (which has none)."""
    headers = superuser_token_headers
    provider = connect_openrouter_provider(client, headers)
    user = _new_user(client)

    with stub_minting_providers() as (_probes, provisioning):
        result = grant_provider(client, headers, provider["id"], [user["id"]])
        drain_tasks()

    provisioning.assert_minted(1)
    row = ai_key_row(client, headers, result["added"][0]["membership_id"])
    assert row["provisioning_status"] == "provisioned"
    assert row["provider_type"] == "openrouter"
    assert row["type"] == "openai_compatible"
