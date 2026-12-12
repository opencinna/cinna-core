"""Drafts the Cinna CLI prepares (step 2): docs/plans/user_messages_step2_plan.md §4.6.

``POST /cli/account/messages/drafts`` (account token) and
``POST /cli/agents/{agent_id}/messages/drafts`` (that agent's CLI token) are
multipart like ``POST /messages``; the CLI reads back only ``{draft_id,
status}``. A user token is refused, and nothing is ever sent from here.

Scenarios:
  1. Account token: 201 with the tool text; a CLI draft has no agent and no
     chat; files follow the send rules; status reads pending, then sent once
     the owner sends it on the web; refusals (user token, no token, bad
     payload, ``reply_to``, the pending cap); only this token's kind of draft.
  2. Per-agent token: the agent is recorded; status reads declined after a
     decline and expired after the TTL; another agent's path and another
     person's draft are refused.

The ``cinna api`` proxy refusing ``messages`` and ``cli`` is a unit test
(``tests/unit/test_api_proxy_policy.py``, P3).
"""
import json
import uuid
from collections.abc import Iterator
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from tests.utils.cli import (
    account_cli_headers,
    cli_auth_headers,
    create_account_setup_token,
    create_setup_token,
    exchange_account_setup_token,
    exchange_setup_token,
)
from tests.utils.fixtures import patch_asyncio_to_thread, setup_default_credentials
from tests.utils.skill_catalog import make_agent_with_env, make_developer
from tests.utils.user_message import (
    CLI_ACCOUNT_DRAFTS,
    CLI_FINAL_NOTE,
    Person,
    agent_side_patches,
    cli_agent_drafts,
    cli_draft_payload,
    create_person,
    decline_draft,
    drafts_pending_count,
    get_draft,
    get_message,
    heard_draft_events,
    list_messages,
    person_from_headers,
    post_cli_draft,
    read_files,
    send_draft,
    set_full_name,
)

patch_asyncio_to_thread = patch_asyncio_to_thread
setup_default_credentials = setup_default_credentials


@pytest.fixture(autouse=True)
def agent_side(
    patch_notifications,  # noqa: ARG001 -- nests inside the conftest patches
    db: Session,
    tmp_path_factory,
) -> Iterator[None]:
    with agent_side_patches(db, tmp_path_factory):
        yield


@pytest.fixture
def owner(client: TestClient, superuser_token_headers: dict[str, str]) -> Person:
    """A developer: account CLI tokens need the role."""
    _, headers = make_developer(client, superuser_token_headers)
    return person_from_headers(client, headers)


def _account_headers(client: TestClient, owner: Person) -> dict[str, str]:
    setup = create_account_setup_token(client, owner.headers)
    return account_cli_headers(exchange_account_setup_token(client, setup["token"])["account_token"])


def _agent_headers(client: TestClient, owner: Person, agent_id: str) -> dict[str, str]:
    setup = create_setup_token(client, owner.headers, agent_id)
    return cli_auth_headers(exchange_setup_token(client, setup["token"])["cli_token"])


def _created(r) -> dict:
    assert r.status_code == 201, r.text
    return r.json()


def _status(client: TestClient, url: str, headers: dict[str, str]) -> tuple[int, dict]:
    r = client.get(url, headers=headers)
    return r.status_code, r.json()


def test_account_token_prepares_a_draft_the_owner_sends_on_the_web(
    client: TestClient, owner: Person, bob: Person
) -> None:
    """
    1. Account token: 201 with the tool text; the draft has no agent, no chat.
    2. The files arrive as the CLI named them; ``.env`` is refused.
    3. Status: pending; the owner sends; status: sent. No notice anywhere.
    4. Refusals: user token, no token, bad payload, ``reply_to``, the cap.
    """
    headers = _account_headers(client, owner)
    report = b"all green\n"
    stored = b"id\n1\n"

    # ── Phase 1: draft ────────────────────────────────────────────────
    created = _created(post_cli_draft(
        client, CLI_ACCOUNT_DRAFTS, headers, cli_draft_payload(bob.email),
        files=[("reports/build.txt", report), ("app-data/storage/x.csv", stored)],
    ))
    assert created == {
        "status": "pending",
        "draft_id": created["draft_id"],
        "message": f"Prepared a message to {bob.email} for the user to approve. {CLI_FINAL_NOTE}",
    }
    draft_id = created["draft_id"]
    draft = get_draft(client, owner, draft_id)
    assert (draft["source"], draft["agent"], draft["session_id"], draft["agent_message_id"]) == (
        "cli", None, None, None
    )
    assert draft["source_label"] == "Cinna CLI"
    assert (draft["recipient"], draft["status"]) == (bob.public, "pending")
    assert [f["name"] for f in draft["files"]] == ["app-data/storage/x.csv", "reports/build.txt"]
    assert drafts_pending_count(client, owner) == 1
    assert heard_draft_events(owner) == [{
        "type": "user_message_draft_created",
        "meta": {"draft_id": draft_id, "session_id": None, "status": "pending"},
    }]
    assert list_messages(client, bob)["count"] == 0

    # ── Phase 2: file rules ───────────────────────────────────────────
    r = post_cli_draft(
        client, CLI_ACCOUNT_DRAFTS, headers, cli_draft_payload(bob.email),
        files=[(".env", b"SECRET=1")],
    )
    assert r.status_code == 400, r.text

    # ── Phase 3: status, send ─────────────────────────────────────────
    status_url = f"{CLI_ACCOUNT_DRAFTS}/{draft_id}"
    assert _status(client, status_url, headers) == (
        200, {"draft_id": draft_id, "status": "pending"}
    )
    sent = send_draft(client, owner, draft_id)
    assert sent["message"]["origin_session_id"] is None
    assert read_files(client, bob, get_message(client, bob, sent["message"]["id"])) == {
        "app-data/storage/x.csv": stored,
        "reports/build.txt": report,
    }
    assert _status(client, status_url, headers) == (200, {"draft_id": draft_id, "status": "sent"})

    # ── Phase 4: refusals ─────────────────────────────────────────────
    payload = cli_draft_payload(bob.email)
    for bad in (owner.headers, None):
        r = post_cli_draft(client, CLI_ACCOUNT_DRAFTS, bad, payload)
        assert r.status_code == 401, r.text
        assert client.get(status_url, headers=bad).status_code == 401
    for bad_payload in (
        {**payload, "reply_to": str(uuid.uuid4())},
        {k: v for k, v in payload.items() if k != "to"},
        "{not json",
        json.dumps({**payload, "title": ""}),
    ):
        r = post_cli_draft(client, CLI_ACCOUNT_DRAFTS, headers, bad_payload)
        assert r.status_code == 422, r.text
    r = post_cli_draft(client, CLI_ACCOUNT_DRAFTS, headers, cli_draft_payload(owner.email))
    assert (r.status_code, r.json()) == (400, {"detail": "recipient_self"})
    _created(post_cli_draft(client, CLI_ACCOUNT_DRAFTS, headers, payload))
    with patch.object(settings, "USER_MESSAGE_MAX_PENDING_DRAFTS", 1):
        r = post_cli_draft(client, CLI_ACCOUNT_DRAFTS, headers, payload)
        assert (r.status_code, r.json()) == (429, {"detail": "too_many_drafts"})
    assert drafts_pending_count(client, owner) == 1
    assert list_messages(client, bob)["count"] == 1


def test_cli_text_for_an_ambiguous_or_unknown_recipient(
    client: TestClient, owner: Person
) -> None:
    """The CLI is promised no ``[Cinna]`` follow-up when the owner must choose."""
    headers = _account_headers(client, owner)
    tag = uuid.uuid4().hex[:8]
    for surname in ("Smith", "Jones"):
        set_full_name(client, create_person(client), f"Anna{tag} {surname}")

    for to, why in (
        (f"Anna{tag}", f'several people match "Anna{tag}"'),
        (f"nobody-{tag}", f'nobody matches "nobody-{tag}"'),
    ):
        created = _created(post_cli_draft(
            client, CLI_ACCOUNT_DRAFTS, headers, cli_draft_payload(to)
        ))
        assert created["message"] == (
            f"Prepared a message for the user to approve; {why}, so they will "
            f"choose the recipient. {CLI_FINAL_NOTE}"
        )


def test_agent_cli_token_drafts_carry_the_agent(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    owner: Person,
    bob: Person,
) -> None:
    """
    1. Per-agent token: 201; the agent is recorded and named as the source.
    2. Status through that agent's path; not through the account path or
       another agent's path.
    3. Declined → ``declined``; a TTL of 0 → ``expired``.
    4. Another person's draft and a user token are refused.
    """
    agent_id, _ = make_agent_with_env(client, owner.headers, f"cli-{uuid.uuid4().hex[:6]}")
    other_agent, _ = make_agent_with_env(client, owner.headers, f"cli2-{uuid.uuid4().hex[:6]}")
    headers = _agent_headers(client, owner, agent_id)
    url = cli_agent_drafts(agent_id)

    # ── Phase 1: draft ────────────────────────────────────────────────
    draft_id = _created(post_cli_draft(client, url, headers, cli_draft_payload(bob.email)))[
        "draft_id"
    ]
    draft = get_draft(client, owner, draft_id)
    assert (draft["source"], draft["session_id"]) == ("cli", None)
    assert draft["agent"]["id"] == agent_id
    assert draft["source_label"] == draft["agent"]["name"]

    # ── Phase 2: status paths ─────────────────────────────────────────
    assert _status(client, f"{url}/{draft_id}", headers) == (
        200, {"draft_id": draft_id, "status": "pending"}
    )
    account = _account_headers(client, owner)
    r = client.get(f"{CLI_ACCOUNT_DRAFTS}/{draft_id}", headers=account)
    assert (r.status_code, r.json()) == (404, {"detail": "Draft not found"})
    r = client.get(f"{cli_agent_drafts(other_agent)}/{draft_id}", headers=headers)
    assert r.status_code in (403, 404), r.text
    r = post_cli_draft(client, cli_agent_drafts(other_agent), headers, cli_draft_payload(bob.email))
    assert r.status_code in (403, 404), r.text

    # ── Phase 3: declined, expired ────────────────────────────────────
    decline_draft(client, owner, draft_id)
    assert _status(client, f"{url}/{draft_id}", headers) == (
        200, {"draft_id": draft_id, "status": "declined"}
    )
    with patch.object(settings, "USER_MESSAGE_DRAFT_TTL_SECONDS", 0):
        late = _created(post_cli_draft(client, url, headers, cli_draft_payload(bob.email)))
    assert _status(client, f"{url}/{late['draft_id']}", headers) == (
        200, {"draft_id": late["draft_id"], "status": "expired"}
    )

    # ── Phase 4: other people ─────────────────────────────────────────
    _, other_headers = make_developer(client, superuser_token_headers)
    other = person_from_headers(client, other_headers)
    theirs = _created(post_cli_draft(
        client, CLI_ACCOUNT_DRAFTS, _account_headers(client, other), cli_draft_payload(bob.email)
    ))["draft_id"]
    r = client.get(f"{url}/{theirs}", headers=headers)
    assert (r.status_code, r.json()) == (404, {"detail": "Draft not found"})
    r = client.get(f"{CLI_ACCOUNT_DRAFTS}/{theirs}", headers=account)
    assert (r.status_code, r.json()) == (404, {"detail": "Draft not found"})
    r = post_cli_draft(client, url, owner.headers, cli_draft_payload(bob.email))
    assert r.status_code == 401, r.text
    assert client.get(f"{url}/{draft_id}", headers=owner.headers).status_code == 401
    assert list_messages(client, bob)["count"] == 0
