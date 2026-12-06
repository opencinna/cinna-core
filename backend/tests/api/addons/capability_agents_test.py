"""Agent capabilities (docs/plans/capability_discovery_p2_plan.md §2, §4, §5, §12 T3 T4).

``agent`` search rows come in three sub-kinds: the caller's other agents
(``own_agent``, action ``delegate``), agents shared with the caller through an
agent2agent MCP connector (``discoverable_agent``, ``connect``) and cloud
bundles from the agent catalog (``catalog_agent``, ``install_agent``). A
proposal of one runs its action in the background (state ``installing``,
one step) and settles with a per-action ``[Cinna]`` continuation.

``InputTaskService.execute_task`` is patched in the delegate scenarios: the
task is created for real, but its agent turn is not started.

Scenarios:
  1. Search: own (self and inactive excluded), discoverable (own and
     ACL-denied excluded, sharer as publisher), catalog (desktop-only and
     installed bundles excluded); lexical rank inside the own rows.
  2. Delegate: brief required (tool error), stored; ``act delegate`` creates
     the task for the target with ``external_ref``, outcome and continuation;
     a second ``act`` 409s; a user trust row never makes it automatic.
  3. Delegate failures: target deactivated -> ``not_found``; the per-session
     task cap -> ``task_limit``; retry reuses ``delegate``.
  4. install_agent creates the consumer agent; an existing install is reused.
  5. connect links an MCP_PROVIDER credential for the producer to this agent;
     search then reports it installed and a new propose is refused.
"""
import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from app.utils import generate_email_confirmation_token
from tests.utils.agent import get_agent, update_agent
from tests.utils.bundle import install_bundle
from tests.utils.capabilities import (
    AGENT_CAPABILITIES,
    CAPABILITIES,
    act_on_proposal,
    agent_propose,
    capability_world,
    continuation_messages,
    create_a2a_connector,
    drain_with_stub,
    get_proposal,
    list_proposals,
    new_session,
    plugin_files,
    plugin_marketplace,
    proposal_action,
    publish_catalog_agent,
    search_capabilities,
)
from tests.utils.catalog import create_desktop_agent
from tests.utils.credential import get_agent_credentials
from tests.utils.input_task import create_task, get_task, list_tasks
from tests.utils.message import list_messages
from tests.utils.skill_catalog import make_agent_with_env, make_developer

EXECUTE_TASK_PATCH = "app.services.tasks.input_task_service.InputTaskService.execute_task"
MCP_BASE_URL = "http://localhost:8000/mcp"


def _tag() -> str:
    # Letters only, so the search tokenizer keeps it whole.
    return "zq" + "".join(c for c in uuid.uuid4().hex if c.isalpha())[:5] + "x"


def _steps(proposal: dict) -> list[tuple[str, str]]:
    return [(s["step"], s["status"]) for s in proposal["progress"]]


def _agent_rows(payload: dict, sub_kind: str) -> list[dict]:
    return [r for r in payload["data"] if r["kind"] == "agent" and r["agent"]["sub_kind"] == sub_kind]


def _confirm_email(client: TestClient, headers: dict[str, str]) -> None:
    """Lift the unconfirmed-user agent limit (5) for a scenario that needs more."""
    email = client.get(f"{settings.API_V1_STR}/users/me", headers=headers).json()["email"]
    token = generate_email_confirmation_token(email=email)
    r = client.post(f"{settings.API_V1_STR}/confirm-email/", json={"token": token})
    assert r.status_code == 200, r.text


@contextmanager
def _no_task_turn():
    """The delegated task is created, but its agent turn never starts."""
    with patch(EXECUTE_TASK_PATCH, AsyncMock(return_value=(True, None, None))) as execute:
        yield execute


@contextmanager
def _mcp_base_url():
    with patch.object(settings, "MCP_SERVER_BASE_URL", MCP_BASE_URL):
        yield


def test_agent_rows_per_sub_kind_with_their_exclusions_and_rank(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str], tmp_path
) -> None:
    """
    1. own: exact > prefix > contains > description; the searching agent and an
       inactive agent are absent; without ``agent_id`` the searching agent is a row.
    2. discoverable: B's agent shared with A; B's unshared agent and A's own
       connector agent are not discoverable rows; the sharer is the publisher.
    3. catalog: a public cloud bundle is a row; a desktop agent and a bundle A
       already installed are not (resolve still reports the install).
    """
    h = superuser_token_headers
    world = capability_world(client, db, h)
    b_user, b_h = make_developer(client, h)
    _, c_h = make_developer(client, h)
    t = _tag()
    _confirm_email(client, world.headers)
    update_agent(client, world.headers, world.agent_id, name=f"{t}-self")

    # ── own agents ────────────────────────────────────────────────────
    exact, _ = make_agent_with_env(client, world.headers, t)
    prefix, _ = make_agent_with_env(client, world.headers, f"{t}-prefix")
    contains, _ = make_agent_with_env(client, world.headers, f"aa-{t}-contains")
    described, _ = make_agent_with_env(client, world.headers, f"desc-{uuid.uuid4().hex[:6]}")
    update_agent(client, world.headers, described, description=f"Handles {t} reconciliation.")
    inactive, _ = make_agent_with_env(client, world.headers, f"{t}-inactive")
    update_agent(client, world.headers, inactive, is_active=False)
    create_a2a_connector(client, world.headers, contains, allowed_user_ids=[b_user["id"]])

    # ── shared agents ─────────────────────────────────────────────────
    shared, _ = make_agent_with_env(client, b_h, f"{t}-shared")
    update_agent(client, b_h, shared, description="Reconciles invoices.")
    connector = create_a2a_connector(client, b_h, shared, allowed_user_ids=[world.owner_id])
    denied, _ = make_agent_with_env(client, b_h, f"{t}-denied")
    create_a2a_connector(client, b_h, denied, allowed_user_ids=[])

    # ── catalog ───────────────────────────────────────────────────────
    listed = publish_catalog_agent(client, c_h, f"{t}-listed")
    installed = publish_catalog_agent(client, c_h, f"{t}-installed")
    consumer = install_bundle(client, world.headers, installed)
    with patch.object(settings, "GIT_STORAGE_DIR", str(tmp_path / "git")):
        create_desktop_agent(client, c_h, display_name=f"{t} desktop", visibility="public")

    with _mcp_base_url():
        found = search_capabilities(client, world.headers, q=t, kinds="agent", agent_id=world.agent_id)
        anonymous = search_capabilities(client, world.headers, q=t, kinds="agent")

    # ── Phase 1: own ──────────────────────────────────────────────────
    own = _agent_rows(found, "own_agent")
    own_ids = [r["agent"]["agent_id"] for r in own]
    # The catalog install is an own agent too; rank the crafted ones.
    assert [i for i in own_ids if i != consumer["id"]] == [exact, prefix, contains, described]
    assert world.agent_id not in own_ids and inactive not in own_ids
    first = own[0]
    assert first["ref"] == f"agent:{exact}" and first["name"] == first["title"] == t
    assert first["source"] == {
        "type": "own_agents", "id": "core-own-agents", "name": "Your agents", "trust": "catalog",
    }
    assert first["installed_state"] is None and first["actions"] == ["delegate"]
    assert first["web_url"].endswith(f"/agent/{exact}")
    assert own[-1]["summary"] == f"Handles {t} reconciliation."
    assert world.agent_id in {r["agent"]["agent_id"] for r in _agent_rows(anonymous, "own_agent")}

    # ── Phase 2: discoverable ─────────────────────────────────────────
    [row] = _agent_rows(found, "discoverable_agent")
    assert row["ref"] == f"agent-connector:{connector['id']}"
    assert row["agent"] == {
        "sub_kind": "discoverable_agent", "agent_id": shared, "bundle_id": None,
        "connector_id": connector["id"],
    }
    assert row["title"] == f"{t}-shared" and row["summary"] == "Reconciles invoices."
    assert row["publisher"] == {"name": b_user.get("full_name") or b_user["email"], "verified": False}
    assert row["source"]["type"] == "agent_connector" and row["source"]["id"] == "core-agent-connectors"
    assert row["web_url"] is None
    assert (row["installed_state"], row["actions"]) == ("not_installed", ["connect"])
    [plain] = _agent_rows(anonymous, "discoverable_agent")
    assert (plain["installed_state"], plain["actions"]) == (None, ["connect"])

    # ── Phase 3: catalog ──────────────────────────────────────────────
    [catalog] = _agent_rows(found, "catalog_agent")
    assert catalog["ref"] == f"catalog-agent:{listed}" and catalog["name"] == listed
    assert catalog["source"] == {
        "type": "agent_catalog", "id": "core-agent-catalog", "name": "Agent catalog", "trust": "catalog",
    }
    assert (catalog["installed_state"], catalog["actions"]) == ("not_installed", ["install_agent"])
    assert catalog["web_url"].endswith(f"/catalog/agents/install/{listed}")
    assert all(f"{t} desktop" != r["title"] for r in found["data"])
    r = client.get(f"{CAPABILITIES}/resolve", headers=world.headers, params={"ref": f"catalog-agent:{installed}"})
    assert r.status_code == 200 and r.json()["installed_state"] == "installed" and r.json()["actions"] == []
    refused = agent_propose(client, world, f"catalog-agent:{installed}")
    assert refused["status"] == "refused" and refused["refusal"]["code"] == "already_installed"


def test_delegate_creates_the_task_for_the_target_and_reports_back(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. Tool errors persist nothing: no brief, a blank brief, an over-long one.
    2. A user trust row exists; propose with a brief -> proposed (never auto),
       actions [delegate], brief stored.
    3. ``/install``, another kind's action -> 422; remember_source -> 422.
    4. ``act delegate`` -> installing [handover pending]; a second act -> 409.
    5. drain -> ready: the task is assigned to the target, keyed
       ``capability:<id>``, from this session; outcome and continuation.
    """
    h = superuser_token_headers
    world = capability_world(client, db, h)
    t = _tag()
    target, _ = make_agent_with_env(client, world.headers, f"{t}-worker")
    ref = f"agent:{target}"

    # ── Phase 1: tool errors ──────────────────────────────────────────
    for brief in (None, "   ", "", "x" * 1001):
        r = client.post(
            f"{AGENT_CAPABILITIES}/propose", headers=world.env_headers,
            json={"session_id": world.session_id, "ref": ref, "reason": "r",
                  **({} if brief is None else {"brief": brief})},
        )
        assert r.status_code == 200, r.text
        assert r.json()["error"]["code"] == "invalid_input", (brief, r.json())
    assert list_proposals(client, world.headers, world.session_id)["count"] == 0

    # ── Phase 2: propose (a trust row does not make it automatic) ─────
    market = plugin_marketplace(client, h, {f"{t}-p": {}}, plugin_files(f"{t}-p"))
    r = client.post(
        f"{CAPABILITIES}/trusted-sources", headers=world.headers,
        json={"scope": "user", "source_id": f"marketplace:{market['id']}"},
    )
    assert r.status_code == 201, r.text
    brief = "Reconcile the March invoices\nMatch each payment to its invoice."
    result = agent_propose(client, world, ref, "Billing work.", brief=brief)
    assert result == {"status": "proposed", "proposal_id": result["proposal_id"], "title": f"{t}-worker"}
    pid = result["proposal_id"]
    proposal = get_proposal(client, world.headers, pid)
    assert proposal["state"] == "proposed" and proposal["auto"] is False
    assert proposal["outcome"] is None and proposal["action"] is None
    assert proposal["brief"] == brief and proposal["actions"] == ["delegate"]
    assert proposal["item"]["agent"]["sub_kind"] == "own_agent"
    assert proposal["can_remember_source"] is False

    # ── Phase 3: refused actions ──────────────────────────────────────
    assert proposal_action(client, world.headers, pid, "install", expected_status=422).json()[
        "detail"]["code"] == "action_not_available"
    for action in ("install_agent", "connect", "use_in_chat", "open"):
        r = act_on_proposal(client, world.headers, pid, action, expected_status=422)
        assert r.json()["detail"]["code"] == "action_not_available", action
    r = act_on_proposal(client, world.headers, pid, "delegate", remember_source="agent", expected_status=422)
    assert r.json()["detail"]["code"] == "source_not_trustable"

    # ── Phase 4-5: delegate ───────────────────────────────────────────
    with _no_task_turn() as execute:
        accepted = act_on_proposal(client, world.headers, pid, "delegate").json()
        assert accepted["state"] == "installing" and accepted["action"] == "delegate"
        assert _steps(accepted) == [("handover", "pending")]
        again = act_on_proposal(client, world.headers, pid, "delegate", expected_status=409)
        assert again.json()["detail"]["code"] == "invalid_transition"
        stub = drain_with_stub()
    assert execute.await_count == 1

    ready = get_proposal(client, world.headers, pid)
    assert ready["state"] == "ready", ready
    assert _steps(ready) == [("handover", "done")]
    outcome = ready["outcome"]
    task = get_task(client, world.headers, outcome["task_id"])
    assert outcome == {
        "task_id": task["id"], "task_ref": task["short_code"] or task["id"],
        "agent_id": target, "agent_name": f"{t}-worker",
    }
    assert task["selected_agent_id"] == target
    assert task["source_session_id"] == world.session_id
    assert task["external_ref"] == f"capability:{pid}"
    assert task["title"] == "Reconcile the March invoices"
    assert brief in task["original_message"]

    [notice] = continuation_messages(list_messages(client, world.headers, world.session_id))
    assert notice["content"] == (
        f"[Cinna] The user delegated the work in your brief to {t}-worker as task "
        f"{outcome['task_ref']}. End your turn; the result arrives later as a message in "
        "this conversation."
    )
    assert "Match each payment" not in notice["content"]  # never quotes the brief
    assert notice["message_metadata"]["system_notice"] == {
        "kind": "capability_proposal", "proposal_id": pid, "state": "ready",
        "action": "delegate", "title": f"{t}-worker", "item_kind": "agent",
    }
    assert len(stub.stream_calls) == 1
    act_on_proposal(client, world.headers, pid, "delegate", expected_status=409)
    proposal_action(client, world.headers, pid, "retry", expected_status=409)


def test_delegate_fails_for_a_deactivated_target_and_at_the_task_cap(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. The target is deactivated after the proposal: ``act delegate`` is
       accepted, the runner fails ``not_found``; no task is created.
    2. The session already created 20 tasks: fails ``task_limit``; retry keeps
       ``action delegate`` and its step, and fails the same way.
    """
    h = superuser_token_headers
    world = capability_world(client, db, h)
    t = _tag()
    gone, _ = make_agent_with_env(client, world.headers, f"{t}-gone")
    busy, _ = make_agent_with_env(client, world.headers, f"{t}-busy")

    # ── Phase 1: target deactivated before the click ──────────────────
    pid = agent_propose(client, world, f"agent:{gone}", brief="Do it.")["proposal_id"]
    update_agent(client, world.headers, gone, is_active=False)
    with _no_task_turn() as execute:
        act_on_proposal(client, world.headers, pid, "delegate")
        drain_with_stub()
    assert execute.await_count == 0
    failed = get_proposal(client, world.headers, pid)
    assert failed["state"] == "failed", failed
    assert failed["error"] == {"code": "not_found", "message": f"{t}-gone is no longer available."}
    [notice] = continuation_messages(list_messages(client, world.headers, world.session_id))
    assert notice["content"] == f"[Cinna] Delegating to {t}-gone failed: {failed['error']['message'].rstrip('.')}."
    assert notice["message_metadata"]["system_notice"]["action"] == "delegate"
    assert list_tasks(client, world.headers, source_session_id=world.session_id)["count"] == 0

    # ── Phase 2: the per-session task cap ─────────────────────────────
    other = new_session(client, world)
    pid = agent_propose(client, world, f"agent:{busy}", brief="One more.", session_id=other)["proposal_id"]
    for i in range(20):
        create_task(client, world.headers, original_message=f"task {i}", source_session_id=other)
    with _no_task_turn() as execute:
        act_on_proposal(client, world.headers, pid, "delegate")
        drain_with_stub()
        failed = get_proposal(client, world.headers, pid)
        assert failed["state"] == "failed"
        assert failed["error"]["code"] == "task_limit"
        assert "limit is 20" in failed["error"]["message"]
        assert ("handover", "failed") in _steps(failed)

        retried = proposal_action(client, world.headers, pid, "retry").json()
        assert retried["state"] == "installing" and retried["action"] == "delegate"
        assert _steps(retried) == [("handover", "pending")]
        drain_with_stub()
    assert execute.await_count == 0
    assert get_proposal(client, world.headers, pid)["error"]["code"] == "task_limit"
    refs = [x["external_ref"] for x in list_tasks(client, world.headers, source_session_id=other)["data"]]
    assert f"capability:{pid}" not in refs


def test_retry_starts_a_delegated_task_whose_turn_never_started(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    """``execute_task`` fails once after the task row is committed: the first
    act ends ``handover_failed``; retry finds the task (never started) and
    starts it again, then the proposal is ``ready``. One task, two executes."""
    h = superuser_token_headers
    world = capability_world(client, db, h)
    t = _tag()
    worker, _ = make_agent_with_env(client, world.headers, f"{t}-worker")
    pid = agent_propose(client, world, f"agent:{worker}", brief="Do it.")["proposal_id"]

    execute = AsyncMock(side_effect=[(False, None, "Environment is down"), (True, None, None)])
    with patch(EXECUTE_TASK_PATCH, execute):
        act_on_proposal(client, world.headers, pid, "delegate")
        drain_with_stub()
        failed = get_proposal(client, world.headers, pid)
        assert failed["state"] == "failed", failed
        assert failed["error"]["code"] == "handover_failed"
        assert execute.await_count == 1

        proposal_action(client, world.headers, pid, "retry")
        drain_with_stub()
    ready = get_proposal(client, world.headers, pid)
    assert ready["state"] == "ready", ready
    assert execute.await_count == 2
    tasks = list_tasks(client, world.headers, source_session_id=world.session_id)["data"]
    assert [x["external_ref"] for x in tasks] == [f"capability:{pid}"]


def test_install_agent_creates_a_consumer_agent_and_reuses_an_existing_install(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. propose ``catalog-agent:<bundle>`` -> actions [install_agent];
       ``act install_agent`` -> installing [create_agent] -> ready with the new
       agent (owned by the caller) and the install_agent continuation.
    2. Proposed first, installed by hand after: the action returns the
       existing install.
    """
    h = superuser_token_headers
    world = capability_world(client, db, h)
    _, pub_h = make_developer(client, h)
    t = _tag()
    bundle = publish_catalog_agent(client, pub_h, f"{t}-books")
    second = publish_catalog_agent(client, pub_h, f"{t}-again")

    # ── Phase 1: install ──────────────────────────────────────────────
    pid = agent_propose(client, world, f"catalog-agent:{bundle}")["proposal_id"]
    proposal = get_proposal(client, world.headers, pid)
    assert proposal["actions"] == ["install_agent"] and proposal["kind"] == "agent"
    title = proposal["item"]["title"]
    accepted = act_on_proposal(client, world.headers, pid, "install_agent").json()
    assert accepted["state"] == "installing" and _steps(accepted) == [("create_agent", "pending")]
    drain_with_stub()

    ready = get_proposal(client, world.headers, pid)
    assert ready["state"] == "ready", ready
    assert _steps(ready) == [("create_agent", "done")]
    created = get_agent(client, world.headers, ready["outcome"]["agent_id"])
    assert ready["outcome"] == {"agent_id": created["id"], "agent_name": created["name"]}
    assert created["id"] != world.agent_id and created["bundle_id"] == bundle
    [notice] = continuation_messages(list_messages(client, world.headers, world.session_id))
    assert notice["content"] == (
        f"[Cinna] The user installed {title} as a new agent ({created['name']}). It is a separate "
        "agent with its own chats and is not connected to you. To hand it work, search for it "
        "and propose it for delegation. Continue the task."
    )
    assert notice["message_metadata"]["system_notice"]["action"] == "install_agent"

    # ── Phase 2: an existing install is reused ────────────────────────
    other = new_session(client, world)
    pid = agent_propose(client, world, f"catalog-agent:{second}", session_id=other)["proposal_id"]
    existing = install_bundle(client, world.headers, second)
    act_on_proposal(client, world.headers, pid, "install_agent")
    drain_with_stub()
    reused = get_proposal(client, world.headers, pid)
    assert reused["state"] == "ready", reused
    assert reused["outcome"]["agent_id"] == existing["id"]


def test_connect_links_the_shared_agent_as_a_tool_provider(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. propose ``agent-connector:<id>`` -> actions [connect].
    2. ``act connect`` -> installing [connect] -> ready; outcome names the
       producer agent; an MCP_PROVIDER credential is linked to this agent.
    3. Search reports the row installed; a new propose is refused
       already_installed.
    """
    h = superuser_token_headers
    world = capability_world(client, db, h)
    b_user, b_h = make_developer(client, h)
    t = _tag()
    producer, _ = make_agent_with_env(client, b_h, f"{t}-ledger")
    connector = create_a2a_connector(client, b_h, producer, allowed_user_ids=[world.owner_id])
    ref = f"agent-connector:{connector['id']}"

    with _mcp_base_url():
        pid = agent_propose(client, world, ref)["proposal_id"]
        proposal = get_proposal(client, world.headers, pid)
        assert proposal["actions"] == ["connect"]
        assert proposal["item"]["publisher"]["name"] == (b_user.get("full_name") or b_user["email"])
        accepted = act_on_proposal(client, world.headers, pid, "connect").json()
        assert accepted["state"] == "installing" and _steps(accepted) == [("connect", "pending")]
        drain_with_stub()

        ready = get_proposal(client, world.headers, pid)
        assert ready["state"] == "ready", ready
        assert _steps(ready) == [("connect", "done")]
        outcome = ready["outcome"]
        assert outcome == {
            "credential_id": outcome["credential_id"],
            "provider_agent_id": producer, "provider_agent_name": f"{t}-ledger",
        }
        linked = get_agent_credentials(client, world.headers, world.agent_id)["data"]
        [credential] = [c for c in linked if c["id"] == outcome["credential_id"]]
        assert credential["type"] == "mcp_provider"

        [notice] = continuation_messages(list_messages(client, world.headers, world.session_id))
        assert notice["content"] == (
            f"[Cinna] The user connected {t}-ledger to you as a tool provider. Its tools are "
            "available from your next turn. Continue the task."
        )
        assert notice["message_metadata"]["system_notice"]["action"] == "connect"

        row = search_capabilities(client, world.headers, q=t, kinds="agent", agent_id=world.agent_id)
        [shared] = _agent_rows(row, "discoverable_agent")
        assert (shared["installed_state"], shared["actions"]) == ("installed", [])
        again = agent_propose(client, world, ref, session_id=new_session(client, world))
        assert again["status"] == "refused" and again["refusal"]["code"] == "already_installed"
