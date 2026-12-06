"""Capability auto-install (docs/plans/capability_discovery_plan.md §6).

A proposal installs without a click only when every guard holds: the server
policy is ``auto_allowed``, the item's source trust is in
``AUTO_INSTALL_TRUSTS`` (= ``{"admin"}``: admin marketplaces), the kind is a
plugin or skill, the user saved a trust row for the source (this agent or all
agents), the item runs no hooks and no stdio MCP server, the session is in
building mode, and fewer than 3 auto installs ran in the session. Otherwise it
is a plain ``proposed`` row whose ``outcome.auto_skipped`` names the guard.

Scenarios:
  1. Trust a marketplace (install + remember_source) -> the next proposal from
     it auto-installs (tool ``auto_installing``) -> ready -> undo -> undone,
     uninstalled, continuation.
  2. Each guard alone downgrades to ``proposed``: policy (``propose``), trust
     (catalog skill, MCP directory entry), hooks, stdio MCP, the 4th auto in a
     session; an agent-scope trust row does not cover another agent, a
     user-scope one does.
  3. An auto install with a sign-in slot stops at ``needs_signin`` (no undo);
     skip-signin -> ready (undo offered).
"""
import json
import uuid

from fastapi.testclient import TestClient
from sqlmodel import Session

from tests.api.catalog.catalog_helpers import publish_skill_package
from tests.utils.addons import create_mcp_entry, mcp_http_body
from tests.utils.agent_env import create_env_with_token
from tests.utils.capabilities import (
    CapabilityWorld,
    agent_propose,
    capability_world,
    continuation_messages,
    drain_with_stub,
    get_proposal,
    list_trusted_sources,
    new_session,
    plugin_files,
    plugin_marketplace,
    proposal_action,
    search_capabilities,
    set_agent_proposals,
)
from tests.utils.credential import get_agent_credentials
from tests.utils.llm_plugin import (
    cinna_plugin_files,
    discover_plugins,
    list_agent_plugins,
    plugins_by_name,
)
from tests.utils.message import list_messages
from tests.utils.oauth_app import create_oauth_app
from tests.utils.session import create_session_via_api
from tests.utils.skill_catalog import make_agent_with_env, make_developer


def _tag() -> str:
    return uuid.uuid4().hex[:8]


def _ref(plugin: dict) -> str:
    return f"core-marketplace:{plugin['id']}"


def _trust(client, world: CapabilityWorld, plugin: dict, scope: str = "agent") -> str:
    """Propose ``plugin``, install it with ``remember_source``, drain; return the proposal id."""
    pid = agent_propose(client, world, _ref(plugin))["proposal_id"]
    assert get_proposal(client, world.headers, pid)["state"] == "proposed"
    proposal_action(client, world.headers, pid, "install", json={"remember_source": scope})
    drain_with_stub()
    assert get_proposal(client, world.headers, pid)["state"] == "ready"
    return pid


def _skipped(client, world: CapabilityWorld, ref: str, guard: str, *, session_id: str | None = None) -> dict:
    result = agent_propose(client, world, ref, session_id=session_id)
    assert result["status"] == "proposed", result
    row = get_proposal(client, world.headers, result["proposal_id"])
    assert row["state"] == "proposed" and row["auto"] is False
    assert row["outcome"] == {"auto_skipped": guard}, row["outcome"]
    return row


def test_trusted_marketplace_auto_installs_and_undo_removes_it(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. First plugin: proposed (no trust row yet); install remembering the
       source for this agent.
    2. Second plugin of the same marketplace: tool ``auto_installing``; the row
       is ``installing`` with ``auto`` and pending steps; drained -> ready,
       ``can_undo``; ``[Cinna]`` continuation.
    3. undo -> ``undone``: the link is gone, a continuation says so; undo
       again -> 409.
    """
    h = superuser_token_headers
    world = capability_world(client, db, h)
    tag = _tag()
    first, second = f"first-{tag}", f"second-{tag}"
    market = plugin_marketplace(client, h, {first: {}, second: {"version": "2.0.0"}},
                                {**plugin_files(first), **plugin_files(second)})
    plugins = plugins_by_name(discover_plugins(client, h, marketplace_id=market["id"]))

    # ── Phase 1: trust the marketplace ────────────────────────────────
    _trust(client, world, plugins[first])
    [trust] = list_trusted_sources(client, world.headers)["data"]
    assert trust["source_id"] == f"marketplace:{market['id']}" and trust["scope"] == "agent"

    # ── Phase 2: the next proposal auto-installs ──────────────────────
    result = agent_propose(client, world, _ref(plugins[second]))
    assert result == {
        "status": "auto_installing", "proposal_id": result["proposal_id"], "title": second, "version": "2.0.0",
    }
    pid = result["proposal_id"]
    row = get_proposal(client, world.headers, pid)
    assert row["state"] == "installing" and row["auto"] is True
    assert {s["status"] for s in row["progress"]} == {"pending"}
    assert row["can_undo"] is False
    stub = drain_with_stub()
    row = get_proposal(client, world.headers, pid)
    assert row["state"] == "ready", row
    assert row["can_undo"] is True
    link_id = row["outcome"]["link_id"]
    assert link_id in {p["id"] for p in list_agent_plugins(client, world.headers, world.agent_id)}
    notices = continuation_messages(list_messages(client, world.headers, world.session_id))
    assert notices[-1]["content"].startswith(f"[Cinna] The user installed {second} ")
    assert notices[-1]["message_metadata"]["system_notice"]["proposal_id"] == pid
    assert len(stub.stream_calls) == 1

    # ── Phase 3: undo ─────────────────────────────────────────────────
    undone = proposal_action(client, world.headers, pid, "undo").json()
    assert undone["state"] == "undone" and undone["can_undo"] is False
    drain_with_stub()
    assert link_id not in {p["id"] for p in list_agent_plugins(client, world.headers, world.agent_id)}
    row = search_capabilities(client, world.headers, q=second, agent_id=world.agent_id)["data"][0]
    assert row["installed_state"] == "not_installed"
    notices = continuation_messages(list_messages(client, world.headers, world.session_id))
    assert notices[-1]["content"] == f"[Cinna] The user removed {second}, which had been installed automatically."
    assert notices[-1]["message_metadata"]["system_notice"]["state"] == "undone"
    r = proposal_action(client, world.headers, pid, "undo", expected_status=409)
    assert r.json()["detail"]["code"] == "invalid_transition"


def test_each_guard_alone_downgrades_to_proposed(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    """
    With a user-scope trust row on an admin marketplace (all guards hold for a
    plain plugin), each case breaks exactly one guard:
      - policy ``propose``                  -> ``policy``
      - a public catalog skill             -> ``trust`` (catalog is not admin)
      - an MCP directory entry             -> ``trust`` (public; the trust guard
                                               runs before the kind guard)
      - a plugin with hooks                -> ``components``
      - a plugin with a stdio MCP server   -> ``components``
      - the 4th auto install in a session  -> ``auto_limit``
    and a new session gets its own budget. An agent-scope trust row does not
    cover the owner's other agent; the user-scope row does.
    """
    h = superuser_token_headers
    world = capability_world(client, db, h)
    tag = _tag()
    anchor, hooked, stdio = f"anchor-{tag}", f"hooked-{tag}", f"stdio-{tag}"
    plains = [f"plain{i}-{tag}" for i in range(5)]
    files = {
        **plugin_files(anchor),
        **plugin_files(hooked, extra={f"plugins/{hooked}/hooks/hooks.json": '{"hooks": {"Stop": []}}'}),
        **plugin_files(stdio, extra={f"plugins/{stdio}/.mcp.json": json.dumps(
            {"mcpServers": {"fs": {"command": "npx", "args": ["x"]}}}
        )}),
    }
    for p in plains:
        files.update(plugin_files(p))
    market = plugin_marketplace(client, h, {n: {} for n in (anchor, hooked, stdio, *plains)}, files)
    plugins = plugins_by_name(discover_plugins(client, h, marketplace_id=market["id"]))

    # Agent-scope trust first: covers this agent only.
    _trust(client, world, plugins[anchor], scope="agent")
    sibling_id, sibling_env = make_agent_with_env(client, world.headers, f"sib-{tag}")
    _, sibling_env_h = create_env_with_token(db, agent_id=sibling_id, owner_id=world.owner_id)
    sibling = CapabilityWorld(
        owner_id=world.owner_id, headers=world.headers, agent_id=sibling_id, env_id=sibling_env,
        env_headers=sibling_env_h,
        session_id=create_session_via_api(client, world.headers, sibling_id, mode="building")["id"],
    )
    sibling_row = _skipped(client, sibling, _ref(plugins[plains[0]]), "trust_row")

    # ── policy ────────────────────────────────────────────────────────
    set_agent_proposals(client, h, "propose")
    _skipped(client, world, _ref(plugins[plains[0]]), "policy")
    set_agent_proposals(client, h, "auto_allowed")

    # ── trust: catalog skill and MCP directory entry ──────────────────
    _, pub_h = make_developer(client, h)
    skill = f"skill-{tag}"
    publish_skill_package(client, pub_h, skill, visibility="public")
    skill_ref = search_capabilities(client, world.headers, q=skill)["data"][0]["ref"]
    assert skill_ref.startswith("core-catalog:")
    _skipped(client, world, skill_ref, "trust")
    mcp = create_mcp_entry(client, h, mcp_http_body(f"mcp-{tag}"))
    assert _skipped(client, world, f"core-mcp-directory:{mcp['id']}", "trust")["kind"] == "mcp"

    # ── components: hooks, stdio MCP ──────────────────────────────────
    _skipped(client, world, _ref(plugins[hooked]), "components")
    _skipped(client, world, _ref(plugins[stdio]), "components")

    # ── auto_limit: three autos per session ───────────────────────────
    # The open-proposal cap (5) would refuse before the auto cap here, so the
    # autos get a session of their own.
    autos = new_session(client, world)
    for name in plains[:3]:
        result = agent_propose(client, world, _ref(plugins[name]), session_id=autos)
        assert result["status"] == "auto_installing", (name, result)
    _skipped(client, world, _ref(plugins[plains[3]]), "auto_limit", session_id=autos)
    drain_with_stub()
    # A fresh session has its own budget.
    assert agent_propose(client, world, _ref(plugins[plains[4]]), session_id=new_session(client, world))[
        "status"
    ] == "auto_installing"
    drain_with_stub()

    # ── user scope covers the sibling agent ───────────────────────────
    proposal_action(client, world.headers, sibling_row["id"], "install", json={"remember_source": "user"})
    drain_with_stub()
    assert {t["scope"] for t in list_trusted_sources(client, world.headers)["data"]} == {"agent", "user"}
    assert agent_propose(client, sibling, _ref(plugins[plains[1]]))["status"] == "auto_installing"
    drain_with_stub()


def test_auto_install_with_a_sign_in_slot_stops_at_needs_signin(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    """OAuth is never automatic: the auto install ends in ``needs_signin`` with
    the OAuth app on the slot and no undo; skip-signin -> ready, undo offered."""
    h = superuser_token_headers
    world = capability_world(client, db, h)
    tag = _tag()
    anchor, oauth = f"anchor-{tag}", f"oauth-{tag}"
    slot = f"https://erp-{tag}.example.com"
    app = create_oauth_app(client, h, api_base_url=slot)
    market = plugin_marketplace(
        client, h, {anchor: {}, oauth: {}},
        {**plugin_files(anchor), **cinna_plugin_files(oauth, [{"slot": slot, "type": "oauth2_app"}])},
    )
    plugins = plugins_by_name(discover_plugins(client, h, marketplace_id=market["id"]))
    _trust(client, world, plugins[anchor])

    result = agent_propose(client, world, _ref(plugins[oauth]))
    assert result["status"] == "auto_installing"
    pid = result["proposal_id"]
    drain_with_stub()
    row = get_proposal(client, world.headers, pid)
    assert row["state"] == "needs_signin", row
    assert row["auto"] is True and row["can_undo"] is False
    [signin] = row["signin"]
    assert signin["slot"] == slot and signin["type"] == "oauth2_app" and signin["connected"] is False
    assert signin["oauth_app"] == {"id": app["id"], "name": app["name"]}
    linked = {c["id"] for c in get_agent_credentials(client, world.headers, world.agent_id)["data"]}
    assert signin["credential_id"] in linked

    ready = proposal_action(client, world.headers, pid, "skip-signin").json()
    assert ready["state"] == "ready" and ready["can_undo"] is True
    assert ready["outcome"]["signin_skipped"] is True
