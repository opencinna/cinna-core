"""Chat-only minting: OpenAI's scoped sequence, and OpenRouter keys.

WHAT THIS FILE PROTECTS
-----------------------
**A full-access key is never handed out when a chat-only one was asked for.**
OpenAI's chat-only mint is three vendor calls — create the service account
(which returns a full-access key), create a scoped key on it, delete the full
key — and every failure part-way through must delete the account, settle the
row ``failed`` with a code the admin can act on, and leave no child credential.
The scenarios below drive each failure point with the vendor's HTTP replaced
(``tests/stubs/key_provisioner_stub.py``) and the real provisioner running.

OpenRouter is a Provider type whose children are ``openai_compatible``
credentials pointed at OpenRouter; its keys are inference-only by nature and
carry a per-key spend limit the Provider sets and re-applies on edit.

Every mint here is started by an admin verb (grant / retry), so it runs as an
*interactive* attempt: background task collected, drained inside the stub.
No test reaches a vendor — ``stub_minting_providers`` covers every Provider
type, OpenRouter included.

Plan: ``docs/plans/ai_provider_key_provisioning_plan.md`` §3, §4, §6, §11.
"""
import threading

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from tests.utils.ai_provider import (
    CHAT_ONLY_SCOPES,
    captured_socket_events,
    key_provisioning_events,
    stub_minting_providers,
)
from tests.utils.background_tasks import drain_tasks
from tests.utils.desktop_auth import obtain_desktop_tokens
from tests.utils.fixtures import (
    BACKGROUND_TASK_TARGETS_FULL,
    patched_background_tasks,
    patched_create_sessions,
)
from tests.utils.key_provisioning import converge_keys, make_membership_due
from tests.utils.managed_ai_credential import (
    KEYS_BASE,
    OPENROUTER_MODEL,
    PROVIDER_BASE,
    ai_key_row,
    connect_minted_provider,
    connect_openrouter_provider,
    grant_provider,
)
from tests.utils.user import create_random_user_with_headers

NEEDS_AGENT_STUBS = False
NEEDS_DEFAULT_CREDENTIALS = False

API = settings.API_V1_STR
PROJECT = "proj_test"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


@pytest.fixture(autouse=True)
def background_and_sessions(db: Session):
    """Collect the immediate mints, revokes and policy re-applies.

    Without this they would be real tasks on the app's loop, running after the
    registry override has been torn down — i.e. against the real vendor.
    """
    with patched_create_sessions(db), patched_background_tasks(
        BACKGROUND_TASK_TARGETS_FULL
    ):
        yield


# ── Helpers ─────────────────────────────────────────────────────────────────


def _new_user(client: TestClient) -> dict:
    user, headers = create_random_user_with_headers(client)
    user["headers"] = headers
    return user


def _admin_id(client: TestClient, headers: dict[str, str]) -> str:
    response = client.get(f"{API}/users/me", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["id"]


def _vendor_calls(provisioning) -> list[tuple[str, str]]:
    """The administration calls in order, minus the spend-limit read every
    OpenAI mint starts with."""
    return [
        (call.method, call.path)
        for call in provisioning.calls
        if not call.path.endswith("/spend_limit")
    ]


def _security_events(
    client: TestClient, headers: dict[str, str], event_type: str
) -> list[dict]:
    response = client.get(
        f"{API}/security-events/", headers=headers, params={"event_type": event_type}
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _own_credentials(client: TestClient, headers: dict[str, str]) -> list[dict]:
    response = client.get(f"{API}/ai-credentials/", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _desktop_keys(client: TestClient, headers: dict[str, str]) -> list[str]:
    """Every decrypted key the account-config bundle hands this user."""
    desktop = obtain_desktop_tokens(client, headers)
    response = client.get(
        f"{API}/external/account-config",
        headers={"Authorization": f"Bearer {desktop['access_token']}"},
    )
    assert response.status_code == 200, response.text
    return [provider["api_key"] for provider in response.json()["providers"]]


def _grant_one(
    client: TestClient, headers: dict[str, str], provider_id: str, user: dict
) -> str:
    """Grant one person; return their membership id (mint not yet drained)."""
    result = grant_provider(client, headers, provider_id, [str(user["id"])])
    assert len(result["added"]) == 1, result
    assert result["added"][0]["provisioning_status"] == "pending"
    return result["added"][0]["membership_id"]


# ── OpenAI: the chat-only sequence ──────────────────────────────────────────


def test_a_chat_only_mint_narrows_the_key_and_discards_the_full_one(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. An OpenAI Provider created without ``chat_only`` is chat-only.
    2. Grant one person; drain the immediate mint inside the stub.
    3. Vendor calls, in order: create the service account → create a key on it
       with exactly the chat-only scopes → delete the full-access key the
       create returned. Nothing else.
    4. The person holds the *scoped* key (account-config), the row says
       ``access: chat_only``, and the recorded ref says the scopes requested
       were granted.
    5. The acting admin was pushed ``minting`` then ``provisioned`` on their
       own room, with no key material in the meta.
    6. No secret appears in any response, event or security event.
    """
    # ── Phase 1: Provider defaults to chat-only ───────────────────────────
    provider_id = connect_minted_provider(
        client, superuser_token_headers, project_id=PROJECT
    )
    provider = client.get(
        f"{PROVIDER_BASE}/{provider_id}", headers=superuser_token_headers
    ).json()
    assert provider["chat_only"] is True
    assert provider["type"] == "openai"
    assert provider["credential_type"] == "openai"
    user = _new_user(client)
    admin_id = _admin_id(client, superuser_token_headers)

    # ── Phase 2: Grant and drain ──────────────────────────────────────────
    with stub_minting_providers() as (_probes, provisioning), captured_socket_events() as emitted:
        membership_id = _grant_one(
            client, superuser_token_headers, provider_id, user
        )
        # The grant request itself reached no vendor.
        assert provisioning.calls == []
        drain_tasks()

    # ── Phase 3: The three calls, in order ────────────────────────────────
    assert _vendor_calls(provisioning) == [
        ("POST", f"/projects/{PROJECT}/service_accounts"),
        ("POST", f"/projects/{PROJECT}/service_accounts/svc_1/api_keys"),
        ("DELETE", f"/projects/{PROJECT}/api_keys/key_1"),
    ]
    scoped_body = provisioning.calls[-2].json_body
    assert scoped_body["scopes"] == list(CHAT_ONLY_SCOPES)
    assert scoped_body["name"] == f"{user['email']} ({membership_id})"
    assert provisioning.scoped_keys == [("svc_1", list(CHAT_ONLY_SCOPES))]
    assert provisioning.deleted_api_keys == ["key_1"]
    assert provisioning.revoked == []

    # ── Phase 4: The scoped key is the one stored ─────────────────────────
    row = ai_key_row(client, superuser_token_headers, membership_id)
    assert row["provisioning_status"] == "provisioned"
    assert row["access"] == "chat_only"
    assert row["provider_type"] == "openai"
    assert row["provider_chat_only"] is True
    assert row["provision_error"] is None
    assert row["child_credential_id"] is not None
    assert "svc_1" in row["key_reference"]
    assert _desktop_keys(client, user["headers"]) == ["sk-proj-minted-1-chat"]

    minted = _security_events(
        client, user["headers"], "admin.ai_credential.minted"
    )
    assert len(minted) == 1, minted
    ref = minted[0]["details"]["external_key_ref"]
    assert ref["access"] == "chat_only"
    assert ref["api_key_id"] == "key_scoped_1"
    assert ref["scopes_requested"] == list(CHAT_ONLY_SCOPES)
    assert ref["scopes_granted"] == ref["scopes_requested"]
    assert "stage" not in ref

    # ── Phase 5: Live updates to the acting admin only ────────────────────
    pushed = key_provisioning_events(emitted)
    assert pushed, emitted
    assert {item["room"] for item in pushed} == {f"user_{admin_id}"}
    assert [item["meta"]["status"] for item in pushed] == ["minting", "provisioned"]
    final = pushed[-1]["meta"]
    assert final["membership_id"] == membership_id
    assert final["provider_id"] == provider_id
    assert final["access"] == "chat_only"
    assert final["error"] is None
    assert set(final) == {
        "membership_id",
        "managed_credential_id",
        "provider_id",
        "status",
        "error",
        "access",
    }

    # ── Phase 6: No vendor value anywhere visible ─────────────────────────
    assert "sk-" not in str(emitted)
    assert "sk-proj" not in str(minted)
    assert "sk-proj" not in str(
        client.get(f"{KEYS_BASE}/", headers=superuser_token_headers).json()
    )


@pytest.mark.parametrize(
    ("vendor_status", "expected_code"),
    [(400, "scopes_rejected"), (500, "scoped_key_failed")],
)
def test_a_refused_scoped_key_deletes_the_account_and_fails_at_once(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    vendor_status: int,
    expected_code: str,
) -> None:
    """
    The scoped-key create fails (a 400 is the vendor rejecting a scope; any
    other status is a plain failure):
      1. the service account — and the full-access key on it — is deleted;
      2. the full key is never deleted on its own and never stored;
      3. the row is ``failed`` at once (an interactive attempt, no backoff)
         with the code, no ref and no child; the person has no credential;
      4. the failure is on the holder's security feed and pushed to the admin.
    """
    provider_id = connect_minted_provider(
        client, superuser_token_headers, project_id=PROJECT
    )
    user = _new_user(client)

    with stub_minting_providers(scoped_key_status=vendor_status) as (
        _probes,
        provisioning,
    ), captured_socket_events() as emitted:
        membership_id = _grant_one(
            client, superuser_token_headers, provider_id, user
        )
        drain_tasks()

    # ── The account is gone; the full key was never handed out ───────────
    assert _vendor_calls(provisioning) == [
        ("POST", f"/projects/{PROJECT}/service_accounts"),
        ("POST", f"/projects/{PROJECT}/service_accounts/svc_1/api_keys"),
        ("DELETE", f"/projects/{PROJECT}/service_accounts/svc_1"),
    ]
    provisioning.assert_revoked("svc_1")
    assert provisioning.deleted_api_keys == []

    # ── Failed at once, nothing left behind ──────────────────────────────
    row = ai_key_row(client, superuser_token_headers, membership_id)
    assert row["provisioning_status"] == "failed"
    assert row["provision_error"] == expected_code
    assert row["child_credential_id"] is None
    assert row["key_reference"] is None
    assert row["access"] is None
    assert _own_credentials(client, user["headers"]) == []

    failures = _security_events(
        client, user["headers"], "admin.ai_credential.mint_failed"
    )
    assert len(failures) == 1, failures
    assert "sk-proj" not in str(failures)
    pushed = key_provisioning_events(emitted)
    assert [item["meta"]["status"] for item in pushed] == ["minting", "failed"]
    assert pushed[-1]["meta"]["error"] == expected_code


def test_a_full_key_that_cannot_be_deleted_takes_the_account_with_it(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    The scoped key was created but the full-access key on the same account
    could not be deleted. Storing the scoped key would leave a full-access key
    live next to it, so the whole account is deleted and the row fails with
    ``full_key_delete_failed``.
    """
    provider_id = connect_minted_provider(
        client, superuser_token_headers, project_id=PROJECT
    )
    user = _new_user(client)

    with stub_minting_providers(full_key_delete_status=500) as (
        _probes,
        provisioning,
    ):
        membership_id = _grant_one(
            client, superuser_token_headers, provider_id, user
        )
        drain_tasks()

    assert _vendor_calls(provisioning) == [
        ("POST", f"/projects/{PROJECT}/service_accounts"),
        ("POST", f"/projects/{PROJECT}/service_accounts/svc_1/api_keys"),
        ("DELETE", f"/projects/{PROJECT}/api_keys/key_1"),
        ("DELETE", f"/projects/{PROJECT}/service_accounts/svc_1"),
    ]
    provisioning.assert_revoked("svc_1")

    row = ai_key_row(client, superuser_token_headers, membership_id)
    assert row["provisioning_status"] == "failed"
    assert row["provision_error"] == "full_key_delete_failed"
    assert row["child_credential_id"] is None
    assert row["key_reference"] is None
    assert _own_credentials(client, user["headers"]) == []


def test_a_cleanup_that_fails_leaves_the_account_named_and_the_retry_revokes_it(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """
    1. The scoped key fails *and* deleting the service account fails: the row
       backs off ``pending`` with ``scoped_mint_cleanup_failed`` — not
       ``failed``, even on an admin verb, because a ``failed`` row is never
       picked up again and the account would stay live — and its ref still
       names the account (the checkpoint written before the scoped call), the
       only record that the account exists.
    2. The next converge pass first revokes the named account, then mints a
       fresh one, which succeeds chat-only.
    """
    provider_id = connect_minted_provider(
        client, superuser_token_headers, project_id=PROJECT
    )
    user = _new_user(client)

    # ── Phase 1: Scoped key and cleanup both fail ────────────────────────
    with stub_minting_providers(
        scoped_key_status=500, account_delete_failures=1
    ) as (_probes, provisioning):
        membership_id = _grant_one(
            client, superuser_token_headers, provider_id, user
        )
        drain_tasks()
    assert provisioning.revoked == []

    row = ai_key_row(client, superuser_token_headers, membership_id)
    assert row["provisioning_status"] == "pending"
    assert row["provision_error"] == "scoped_mint_cleanup_failed"
    assert row["child_credential_id"] is None
    assert row["key_reference"] is not None
    assert "svc_1" in row["key_reference"]

    # ── Phase 2: Converge revokes the named account before minting again ─
    make_membership_due(db, user["id"])
    with stub_minting_providers() as (_probes, provisioning):
        converge_keys(db)

    calls = _vendor_calls(provisioning)
    assert calls[0] == ("DELETE", f"/projects/{PROJECT}/service_accounts/svc_1")
    assert calls[1:] == [
        ("POST", f"/projects/{PROJECT}/service_accounts"),
        ("POST", f"/projects/{PROJECT}/service_accounts/svc_1/api_keys"),
        ("DELETE", f"/projects/{PROJECT}/api_keys/key_1"),
    ]
    row = ai_key_row(client, superuser_token_headers, membership_id)
    assert row["provisioning_status"] == "provisioned"
    assert row["access"] == "chat_only"
    assert row["provision_error"] is None


def test_a_full_access_provider_mints_in_one_call(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """``chat_only=false``: the single-call mint, recorded ``access: full``.

    The create's own key is the stored key; no scoped key is created and
    nothing is deleted.
    """
    provider_id = connect_minted_provider(
        client, superuser_token_headers, project_id=PROJECT, chat_only=False
    )
    assert (
        client.get(
            f"{PROVIDER_BASE}/{provider_id}", headers=superuser_token_headers
        ).json()["chat_only"]
        is False
    )
    user = _new_user(client)

    with stub_minting_providers() as (_probes, provisioning):
        membership_id = _grant_one(
            client, superuser_token_headers, provider_id, user
        )
        drain_tasks()

    assert _vendor_calls(provisioning) == [
        ("POST", f"/projects/{PROJECT}/service_accounts"),
    ]
    assert provisioning.scoped_keys == []
    assert provisioning.deleted_api_keys == []

    row = ai_key_row(client, superuser_token_headers, membership_id)
    assert row["provisioning_status"] == "provisioned"
    assert row["access"] == "full"
    assert row["provider_chat_only"] is False
    assert _desktop_keys(client, user["headers"]) == ["sk-proj-minted-1"]
    ref = _security_events(
        client, user["headers"], "admin.ai_credential.minted"
    )[0]["details"]["external_key_ref"]
    assert ref["access"] == "full"
    assert ref["scopes_requested"] == []
    assert ref["scopes_granted"] is None


def test_a_full_key_without_an_id_takes_the_account_and_a_null_key_proceeds(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. The account create returns a full-access key with a value but no
       ``id``: it cannot be deleted by handle, so the whole account goes
       before any scoped key is made and the row fails ``no_key_handle``.
    2. The account create returns ``api_key: null``: no full-access key
       exists, so the mint proceeds to the scoped key with nothing to delete,
       and the person holds the chat-only key.
    """
    provider_id = connect_minted_provider(
        client, superuser_token_headers, project_id=PROJECT
    )

    # ── Phase 1: A full key with no handle ───────────────────────────────
    user = _new_user(client)
    with stub_minting_providers(omit_full_key_id=True) as (
        _probes,
        provisioning,
    ):
        membership_id = _grant_one(
            client, superuser_token_headers, provider_id, user
        )
        drain_tasks()

    assert _vendor_calls(provisioning) == [
        ("POST", f"/projects/{PROJECT}/service_accounts"),
        ("DELETE", f"/projects/{PROJECT}/service_accounts/svc_1"),
    ]
    row = ai_key_row(client, superuser_token_headers, membership_id)
    assert row["provisioning_status"] == "failed"
    assert row["provision_error"] == "no_key_handle"
    assert row["child_credential_id"] is None
    assert row["key_reference"] is None
    assert _own_credentials(client, user["headers"]) == []

    # ── Phase 2: No full key at all → straight to the scoped key ─────────
    other = _new_user(client)
    with stub_minting_providers(omit_secret=True) as (_probes, provisioning):
        other_membership_id = _grant_one(
            client, superuser_token_headers, provider_id, other
        )
        drain_tasks()

    assert _vendor_calls(provisioning) == [
        ("POST", f"/projects/{PROJECT}/service_accounts"),
        ("POST", f"/projects/{PROJECT}/service_accounts/svc_1/api_keys"),
    ]
    row = ai_key_row(client, superuser_token_headers, other_membership_id)
    assert row["provisioning_status"] == "provisioned"
    assert row["access"] == "chat_only"
    assert _desktop_keys(client, other["headers"]) == ["sk-proj-minted-1-chat"]


# ── OpenRouter ──────────────────────────────────────────────────────────────


def test_openrouter_mints_limited_keys_reapplies_edits_and_revokes(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. Connect with no limit → the server fills in $10 / monthly; the Provider
       is ``openrouter``, chat-only, writing ``openai_compatible`` children.
    2. Grant → one ``POST /keys`` carrying the name and the limit.
    3. The person holds an ``openai_compatible`` credential on OpenRouter's
       base URL with the Provider's model; the row reads chat-only.
    4. Edit the limit → ``PATCH /keys/{hash}`` for the provisioned key.
    5. A limit edit the vendor refuses → the key keeps its old limit and the
       holder's feed records ``admin.ai_credential.policy_reapply_failed``.
    6. Revoke the key → ``DELETE /keys/{hash}``; a 404 (already gone) is
       success.
    """
    # ── Phase 1: Connect ─────────────────────────────────────────────────
    provider = connect_openrouter_provider(client, superuser_token_headers)
    provider_id = provider["id"]
    assert provider["type"] == "openrouter"
    assert provider["credential_type"] == "openai_compatible"
    assert provider["kind"] == "minted"
    assert provider["chat_only"] is True
    assert provider["model"] == OPENROUTER_MODEL
    assert provider["config"]["limit_usd"] == 10
    assert provider["config"]["limit_reset"] == "monthly"
    user = _new_user(client)

    # ── Phase 2: Grant → one create call with the limit ──────────────────
    with stub_minting_providers() as (_probes, provisioning):
        membership_id = _grant_one(
            client, superuser_token_headers, provider_id, user
        )
        drain_tasks()

    assert _vendor_calls(provisioning) == [("POST", "/keys")]
    assert provisioning.calls[0].json_body == {
        "name": f"{user['email']} ({membership_id})",
        "limit": 10,
        "limit_reset": "monthly",
    }

    # ── Phase 3: The child and the row ───────────────────────────────────
    row = ai_key_row(client, superuser_token_headers, membership_id)
    assert row["provisioning_status"] == "provisioned"
    assert row["type"] == "openai_compatible"
    assert row["provider_type"] == "openrouter"
    assert row["access"] == "chat_only"
    assert row["provider_chat_only"] is True
    assert row["key_reference"] == "hash_1"

    credentials = _own_credentials(client, user["headers"])
    assert len(credentials) == 1, credentials
    child = credentials[0]
    assert child["type"] == "openai_compatible"
    assert child["base_url"] == OPENROUTER_BASE_URL
    assert child["model"] == OPENROUTER_MODEL
    assert child["is_admin_managed"] is True
    assert _desktop_keys(client, user["headers"]) == ["sk-or-v1-minted-1"]

    # ── Phase 4: A limit edit re-applies to the existing key ─────────────
    with stub_minting_providers() as (_probes, provisioning):
        edited = client.patch(
            f"{PROVIDER_BASE}/{provider_id}",
            headers=superuser_token_headers,
            json={"config": {"limit_usd": 25, "limit_reset": "weekly"}},
        )
        assert edited.status_code == 200, edited.text
        assert provisioning.calls == []  # not on the request path
        drain_tasks()
    assert provisioning.patched == [
        ("hash_1", {"limit": 25, "limit_reset": "weekly"})
    ]

    # ── Phase 5: A refused re-apply is recorded on the holder's feed ─────
    with stub_minting_providers(openrouter={"patch_status": 500}):
        edited = client.patch(
            f"{PROVIDER_BASE}/{provider_id}",
            headers=superuser_token_headers,
            json={"config": {"limit_usd": 30, "limit_reset": "weekly"}},
        )
        assert edited.status_code == 200, edited.text
        drain_tasks()
    refused = _security_events(
        client, user["headers"], "admin.ai_credential.policy_reapply_failed"
    )
    assert len(refused) == 1, refused
    details = refused[0]["details"]
    assert details["reason"] == "provider_error"
    assert details["external_key_ref"]["key_hash"] == "hash_1"
    # The ref still carries the limit the key actually has.
    assert details["external_key_ref"]["limit_usd"] == 25
    assert "sk-or" not in str(refused)

    # ── Phase 6: Revoke; a 404 at the vendor is success ──────────────────
    with stub_minting_providers(openrouter={"revoke_status": 404}) as (
        _probes,
        provisioning,
    ):
        revoked = client.delete(
            f"{KEYS_BASE}/{membership_id}", headers=superuser_token_headers
        )
        assert revoked.status_code == 200, revoked.text
        drain_tasks()
    assert _vendor_calls(provisioning) == [("DELETE", "/keys/hash_1")]
    assert _own_credentials(client, user["headers"]) == []
    assert _security_events(
        client, user["headers"], "admin.ai_credential.revoke_failed"
    ) == []
    assert len(
        _security_events(client, user["headers"], "admin.ai_credential.revoked")
    ) == 1


def test_a_limit_reapply_never_overwrites_a_key_rotated_under_it(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. Grant → key ``hash_1``.
    2. Edit the limit; while the re-apply awaits ``PATCH /keys/hash_1``, the
       admin rotates the key and the re-mint settles with ``hash_2``.
    3. The re-apply finishes and must not write ``hash_1``'s ref back over the
       row: the row still names ``hash_2``, the key that is actually live.
    """
    provider_id = connect_openrouter_provider(client, superuser_token_headers)["id"]
    user = _new_user(client)
    held: dict[str, str] = {}

    def rotate_and_remint() -> None:
        response = client.post(
            f"{KEYS_BASE}/{held['membership_id']}/rotate",
            headers=superuser_token_headers,
        )
        assert response.status_code == 200, response.text
        # The re-mint runs to completion inside the PATCH await. A thread,
        # because this hook is called from inside the draining event loop.
        worker = threading.Thread(target=drain_tasks)
        worker.start()
        worker.join()

    with stub_minting_providers(openrouter={"on_patch": rotate_and_remint}) as (
        _probes,
        provisioning,
    ):
        held["membership_id"] = _grant_one(
            client, superuser_token_headers, provider_id, user
        )
        drain_tasks()
        assert ai_key_row(
            client, superuser_token_headers, held["membership_id"]
        )["key_reference"] == "hash_1"

        edited = client.patch(
            f"{PROVIDER_BASE}/{provider_id}",
            headers=superuser_token_headers,
            json={"config": {"limit_usd": 25, "limit_reset": "weekly"}},
        )
        assert edited.status_code == 200, edited.text
        drain_tasks()

    assert provisioning.patched == [
        ("hash_1", {"limit": 25, "limit_reset": "weekly"})
    ]
    assert provisioning.minted == ["hash_1", "hash_2"]
    row = ai_key_row(client, superuser_token_headers, held["membership_id"])
    assert row["provisioning_status"] == "provisioned"
    assert row["key_reference"] == "hash_2"
    assert _desktop_keys(client, user["headers"]) == ["sk-or-v1-minted-2"]


def test_a_limit_edited_during_a_mint_reaches_the_new_key(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. Grant; while the mint awaits ``POST /keys`` (config already read, $10 /
       monthly), the admin edits the limit to $25 / weekly and that edit's
       re-apply runs — it finds no ``provisioned`` key to update.
    2. The mint settles ``provisioned`` with the old limit, re-reads the
       Provider, and pushes the new limit onto the key it just made.
    3. A later refused re-apply reports the ref as carrying $25: the row
       records the limit the key actually has.
    """
    provider_id = connect_openrouter_provider(client, superuser_token_headers)["id"]
    user = _new_user(client)

    def edit_limit_mid_mint() -> None:
        edited = client.patch(
            f"{PROVIDER_BASE}/{provider_id}",
            headers=superuser_token_headers,
            json={"config": {"limit_usd": 25, "limit_reset": "weekly"}},
        )
        assert edited.status_code == 200, edited.text
        # The edit's re-apply runs now, inside the mint's vendor await. A
        # thread, because this hook is called from inside the draining loop.
        worker = threading.Thread(target=drain_tasks)
        worker.start()
        worker.join()

    with stub_minting_providers(openrouter={"on_mint": edit_limit_mid_mint}) as (
        _probes,
        provisioning,
    ):
        membership_id = _grant_one(
            client, superuser_token_headers, provider_id, user
        )
        drain_tasks()

    assert provisioning.calls[0].json_body["limit"] == 10  # read before the edit
    assert provisioning.patched == [
        ("hash_1", {"limit": 25, "limit_reset": "weekly"})
    ]
    row = ai_key_row(client, superuser_token_headers, membership_id)
    assert row["provisioning_status"] == "provisioned"
    assert row["key_reference"] == "hash_1"

    with stub_minting_providers(openrouter={"patch_status": 500}):
        edited = client.patch(
            f"{PROVIDER_BASE}/{provider_id}",
            headers=superuser_token_headers,
            json={"config": {"limit_usd": 30, "limit_reset": "weekly"}},
        )
        assert edited.status_code == 200, edited.text
        drain_tasks()
    refused = _security_events(
        client, user["headers"], "admin.ai_credential.policy_reapply_failed"
    )
    assert len(refused) == 1, refused
    assert refused[0]["details"]["external_key_ref"]["limit_usd"] == 25
    assert refused[0]["details"]["external_key_ref"]["limit_reset"] == "weekly"
