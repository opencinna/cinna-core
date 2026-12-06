"""Knowledge capabilities (docs/plans/capability_discovery_p2_plan.md §2, §3, §4.2, §5, §12 T2).

Knowledge articles from the caller's accessible sources are ``knowledge``
search rows. The agent proposes one; the user's ``use_in_chat`` takes it
straight to ``ready`` with no server work, and the ``[Cinna]`` continuation
tells the agent which article to read. ``open`` is client-only.

Articles are inserted through the documented DB seam in
``tests/utils/knowledge_article.py``; the query embedding is patched.

Scenarios:
  1. Row shape (ref, source, trust admin, actions, web_url); the article route
     serves an accessible article, 404 for a private / unknown one.
  2. propose -> ``act use_in_chat`` -> ready; the continuation names the
     article id and ``query_integration_knowledge``; ``system_notice.action``.
     ``open``, ``/install`` and other kinds' actions -> 422; a repeat -> 409.
  3. dismiss wording; an article that became inaccessible -> 409 ``not_found``.
"""
import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlmodel import Session

from app.core.config import settings
from tests.utils.capabilities import (
    CAPABILITIES,
    act_on_proposal,
    agent_propose,
    capability_world,
    continuation_messages,
    drain_with_stub,
    get_proposal,
    list_proposals,
    new_session,
    proposal_action,
    search_capabilities,
)
from tests.utils.knowledge_article import (
    connected_knowledge_source,
    insert_knowledge_article,
    patched_query_embedding,
)
from tests.utils.knowledge_source import update_knowledge_source
from tests.utils.message import list_messages


def _tag() -> str:
    return uuid.uuid4().hex[:8]


def _article_url(article_id: str) -> str:
    return f"{CAPABILITIES}/knowledge-articles/{article_id}"


def test_knowledge_row_shape_and_article_route_follow_source_access(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. A developer's knowledge search shows the public source's article only.
    2. The row: ref, kind, title, summary, publisher, source (trust admin),
       no adds, no installed state, actions use_in_chat + open, web_url.
    3. Article route: accessible -> 200 with full content; private, unknown,
       bad id -> 404 ``not_found``; the superuser reads the private one.
    """
    h = superuser_token_headers
    world = capability_world(client, db, h)
    tag = _tag()
    public = connected_knowledge_source(client, h, name=f"kb-{tag}")
    private = connected_knowledge_source(client, h, access_level="private")
    content = "# Invoice API\n\nUse POST /invoices with a bearer token.\n" + "x" * 5000
    article_id = insert_knowledge_article(
        db, public["id"], title=f"Invoice API {tag}", description="Calling the invoice API.",
        content=content, tags=["billing"],
    )
    hidden_id = insert_knowledge_article(db, private["id"], title=f"Hidden {tag}")

    # ── Phase 1-2: the row ────────────────────────────────────────────
    with patched_query_embedding():
        rows = search_capabilities(client, world.headers, q="invoice api", kinds="knowledge")["data"]
    assert [r["ref"] for r in rows] == [f"knowledge:{article_id}"]
    [row] = rows
    assert row["kind"] == "knowledge"
    assert row["name"] == row["title"] == f"Invoice API {tag}"
    assert row["summary"] == "Calling the invoice API."
    assert row["publisher"] == {"name": f"kb-{tag}", "verified": False}
    assert row["source"] == {
        "type": "knowledge_source", "id": f"knowledge-source:{public['id']}",
        "name": f"kb-{tag}", "trust": "admin",
    }
    assert row["adds"] == [] and row["requires"] == {"credentials": []}
    assert row["installed_state"] is None
    assert row["actions"] == ["use_in_chat", "open"]
    assert row["web_url"] == f"{settings.FRONTEND_HOST.rstrip('/')}/knowledge/{article_id}"
    assert row["agent"] is None

    # With an agent the row is the same: knowledge has no installed state.
    with patched_query_embedding():
        with_agent = search_capabilities(
            client, world.headers, q="invoice api", kinds="knowledge", agent_id=world.agent_id,
        )["data"]
    assert with_agent == rows

    # ── Phase 3: the article route ────────────────────────────────────
    r = client.get(_article_url(article_id), headers=world.headers)
    assert r.status_code == 200, r.text
    article = r.json()
    assert article["id"] == article_id and article["title"] == f"Invoice API {tag}"
    assert article["content"] == content  # no cap
    assert article["description"] == "Calling the invoice API."
    assert article["tags"] == ["billing"] and article["file_path"].startswith("articles/")
    assert article["source"] == {"id": public["id"], "name": f"kb-{tag}"}
    assert article["web_url"] == row["web_url"]

    for missing in (hidden_id, str(uuid.uuid4())):
        r = client.get(_article_url(missing), headers=world.headers)
        assert r.status_code == 404, missing
        assert r.json()["detail"]["code"] == "not_found"
    assert client.get(_article_url("not-a-uuid"), headers=world.headers).status_code == 422
    # Access, not existence, is the rule: the superuser reads the private one.
    assert client.get(_article_url(hidden_id), headers=h).status_code == 200
    assert client.get(_article_url(article_id)).status_code in (401, 403)

    # A source turned private disappears from search and from the route.
    update_knowledge_source(client, h, public["id"], access_level="private")
    assert client.get(_article_url(article_id), headers=world.headers).status_code == 404
    with patched_query_embedding() as embed:
        assert search_capabilities(client, world.headers, q="invoice api", kinds="knowledge")["data"] == []
    assert embed.call_count == 0  # no accessible source, no embedding call


def test_use_in_chat_goes_straight_to_ready_and_names_the_article(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. propose ``knowledge:<id>`` (a brief is ignored) -> proposed, actions
       use_in_chat + open, action null, never auto.
    2. ``/install``, ``act open``, ``act delegate`` -> 422 action_not_available;
       ``remember_source`` -> 422 source_not_trustable; still proposed.
    3. ``act use_in_chat`` -> 202 ready, outcome {article_id}, no steps.
    4. One ``[Cinna]`` continuation naming the article id and
       ``query_integration_knowledge``; system_notice carries the action.
    5. Every further action -> 409 invalid_transition.
    """
    h = superuser_token_headers
    world = capability_world(client, db, h)
    tag = _tag()
    source = connected_knowledge_source(client, h, name=f"kb-{tag}")
    title = f"Invoice API {tag}"
    article_id = insert_knowledge_article(db, source["id"], title=title)
    ref = f"knowledge:{article_id}"

    # ── Phase 1: propose ──────────────────────────────────────────────
    result = agent_propose(client, world, ref, brief="Ignored for knowledge.")
    assert result == {"status": "proposed", "proposal_id": result["proposal_id"], "title": title}
    pid = result["proposal_id"]
    proposal = get_proposal(client, world.headers, pid)
    assert proposal["kind"] == "knowledge" and proposal["state"] == "proposed"
    assert proposal["actions"] == ["use_in_chat", "open"]
    assert proposal["action"] is None and proposal["brief"] is None
    assert proposal["auto"] is False and proposal["outcome"] is None
    assert proposal["can_remember_source"] is False
    assert proposal["item"]["ref"] == ref and proposal["item"]["source"]["trust"] == "admin"
    assert proposal["item"]["web_url"].endswith(f"/knowledge/{article_id}")

    # ── Phase 2: refused actions ──────────────────────────────────────
    r = proposal_action(client, world.headers, pid, "install", expected_status=422)
    assert r.json()["detail"]["code"] == "action_not_available"
    for action in ("open", "delegate", "install", "connect"):
        r = act_on_proposal(client, world.headers, pid, action, expected_status=422)
        assert r.json()["detail"]["code"] == "action_not_available", action
    r = act_on_proposal(
        client, world.headers, pid, "use_in_chat", remember_source="user", expected_status=422,
    )
    assert r.json()["detail"]["code"] == "source_not_trustable"
    r = act_on_proposal(client, world.headers, pid, "fly", expected_status=422)  # not an action
    assert get_proposal(client, world.headers, pid)["state"] == "proposed"

    # ── Phase 3: use in chat ──────────────────────────────────────────
    ready = act_on_proposal(client, world.headers, pid, "use_in_chat").json()
    assert ready["state"] == "ready" and ready["action"] == "use_in_chat"
    assert ready["outcome"] == {"article_id": article_id}
    assert ready["progress"] == [] and ready["error"] is None and ready["can_undo"] is False
    stub = drain_with_stub()

    # ── Phase 4: the continuation ─────────────────────────────────────
    [notice] = continuation_messages(list_messages(client, world.headers, world.session_id))
    assert notice["content"] == (
        f'[Cinna] The user wants you to use the knowledge article "{title}" (source kb-{tag}) '
        "in this chat. Read it with the knowledge tool: query_integration_knowledge with "
        f'article_ids ["{article_id}"], then continue the task.'
    )
    assert notice["message_metadata"]["system_notice"] == {
        "kind": "capability_proposal", "proposal_id": pid, "state": "ready",
        "action": "use_in_chat", "title": title, "item_kind": "knowledge",
    }
    assert len(stub.stream_calls) == 1

    # ── Phase 5: settled ──────────────────────────────────────────────
    for action in ("use_in_chat", "open"):
        r = act_on_proposal(client, world.headers, pid, action, expected_status=409)
        assert r.json()["detail"]["code"] == "invalid_transition"
    for action in ("dismiss", "retry", "undo"):
        proposal_action(client, world.headers, pid, action, expected_status=409)
    assert get_proposal(client, world.headers, pid)["state"] == "ready"


def test_dismissed_and_vanished_articles(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. dismiss -> the knowledge wording; ``action`` stays null.
    2. The source turns private after the proposal: ``use_in_chat`` -> 409
       ``not_found`` and the proposal stays proposed.
    3. A propose in a conversation-mode session is refused like any kind.
    """
    h = superuser_token_headers
    world = capability_world(client, db, h)
    tag = _tag()
    source = connected_knowledge_source(client, h)
    title = f"Runbook {tag}"
    ref = f"knowledge:{insert_knowledge_article(db, source['id'], title=title)}"

    # ── Phase 1: dismiss ──────────────────────────────────────────────
    pid = agent_propose(client, world, ref)["proposal_id"]
    dismissed = proposal_action(client, world.headers, pid, "dismiss").json()
    assert dismissed["state"] == "dismissed" and dismissed["action"] is None
    drain_with_stub()
    [notice] = continuation_messages(list_messages(client, world.headers, world.session_id))
    assert notice["content"] == (
        f'[Cinna] The user dismissed the knowledge article "{title}". Do not use it unless they ask.'
    )
    assert notice["message_metadata"]["system_notice"]["action"] is None

    # ── Phase 2: vanished ─────────────────────────────────────────────
    other = new_session(client, world)
    pid = agent_propose(client, world, ref, session_id=other)["proposal_id"]
    update_knowledge_source(client, h, source["id"], access_level="private")
    r = act_on_proposal(client, world.headers, pid, "use_in_chat", expected_status=409)
    assert r.json()["detail"]["code"] == "not_found"
    assert title in r.json()["detail"]["message"]
    assert get_proposal(client, world.headers, pid)["state"] == "proposed"
    # A fresh propose of the now-inaccessible article is refused not_found.
    gone = agent_propose(client, world, ref, session_id=other)
    assert gone["status"] == "refused" and gone["refusal"]["code"] == "not_found"

    # ── Phase 3: conversation mode ────────────────────────────────────
    update_knowledge_source(client, h, source["id"], access_level="public")
    chat = new_session(client, world, mode="conversation")
    refused = agent_propose(client, world, ref, session_id=chat)
    assert refused["refusal"]["code"] == "conversation_mode"
    [row] = list_proposals(client, world.headers, chat)["data"]
    assert row["kind"] == "knowledge" and row["item"]["title"] == title


def test_a_failed_vector_search_statement_still_returns_the_warning(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    """The vector search runs SQL on the request's session; a statement that
    really fails (aborting the transaction) must be rolled back to a savepoint,
    so the policy lookup after it works and the search answers 200 with the
    ``knowledge_unavailable`` warning instead of a 500."""
    h = superuser_token_headers
    world = capability_world(client, db, h)
    source = connected_knowledge_source(client, h, name=f"kb-{_tag()}")
    insert_knowledge_article(db, source["id"], title="Any article")

    def broken_search(*, session: Session, **_: object) -> list:
        session.exec(text("SELECT * FROM table_that_does_not_exist_zq"))  # type: ignore[call-overload]
        return []

    with patched_query_embedding(), patch(
        "app.services.addons.capability_knowledge_source.search_knowledge", broken_search
    ):
        result = search_capabilities(client, world.headers, q="any article", kinds="knowledge")
    assert result["warnings"] == ["knowledge_unavailable"]
    assert result["data"] == [] and "policy" in result
