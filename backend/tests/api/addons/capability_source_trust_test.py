"""Auto-install trusted sources (docs/plans/capability_discovery_plan.md §3.5, §6).

Rows are created only by ``POST /capabilities/proposals/{id}/install
{remember_source}``; ``GET /capabilities/trusted-sources`` lists the caller's
own, newest first, with the server ``policy``; ``DELETE`` revokes one.

Scenarios:
  1. remember_source ``agent`` creates an agent-scope row (a repeat is a
     no-op), ``user`` a user-scope row; the list carries agent_name, source
     name, policy; another user sees none of them.
  2. ``can_remember_source`` on a proposal agrees with the 422
     ``source_not_trustable`` rule for every policy value x trust
     ``admin | catalog | public``: only ``admin`` under ``auto_allowed``.
  3. ``policy.agent_proposals`` follows the server config; rows stay listed.
  4. DELETE: own -> 204 and gone; another user's or a missing id -> 404;
     deleting the agent cascades its agent-scope rows only.
"""
import uuid

from fastapi.testclient import TestClient
from sqlmodel import Session

from tests.api.catalog.catalog_helpers import publish_skill_package
from tests.utils.addons import create_mcp_entry, mcp_http_body
from tests.utils.agent import get_agent
from tests.utils.capabilities import (
    API,
    CAPABILITIES,
    agent_propose,
    capability_world,
    drain_with_stub,
    get_proposal,
    list_trusted_sources,
    plugin_files,
    plugin_marketplace,
    proposal_action,
    search_capabilities,
    set_agent_proposals,
)
from tests.utils.llm_plugin import discover_plugins, get_marketplace, plugins_by_name
from tests.utils.skill_catalog import make_developer


def _tag() -> str:
    return uuid.uuid4().hex[:8]


def _ref(plugin: dict) -> str:
    return f"core-marketplace:{plugin['id']}"


def test_remember_source_creates_rows_once_per_scope_and_lists_them(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    h = superuser_token_headers
    world = capability_world(client, db, h)
    tag = _tag()
    names = [f"p{i}-{tag}" for i in range(3)]
    files: dict[str, str] = {}
    for n in names:
        files.update(plugin_files(n))
    market = plugin_marketplace(client, h, {n: {} for n in names}, files)
    market_name = get_marketplace(client, h, market["id"])["name"]
    plugins = plugins_by_name(discover_plugins(client, h, marketplace_id=market["id"]))
    # All three proposed before any trust exists.
    pids = [agent_propose(client, world, _ref(plugins[n]))["proposal_id"] for n in names]
    assert list_trusted_sources(client, world.headers) == {
        "data": [], "count": 0, "policy": {"agent_proposals": "auto_allowed"},
    }

    # ── agent scope, then a repeat ────────────────────────────────────
    proposal_action(client, world.headers, pids[0], "install", json={"remember_source": "agent"})
    proposal_action(client, world.headers, pids[1], "install", json={"remember_source": "agent"})
    [agent_row] = list_trusted_sources(client, world.headers)["data"]
    agent_name = get_agent(client, world.headers, world.agent_id)["name"]
    assert agent_row["scope"] == "agent"
    assert agent_row["agent_id"] == world.agent_id and agent_row["agent_name"] == agent_name
    assert agent_row["source_id"] == f"marketplace:{market['id']}"
    assert agent_row["source_name"] == market_name
    assert agent_row["created_at"]

    # ── user scope ────────────────────────────────────────────────────
    proposal_action(client, world.headers, pids[2], "install", json={"remember_source": "user"})
    listed = list_trusted_sources(client, world.headers)
    assert listed["count"] == 2
    user_row = listed["data"][0]  # newest first
    assert user_row["scope"] == "user"
    assert user_row["agent_id"] is None and user_row["agent_name"] is None
    assert user_row["source_id"] == agent_row["source_id"]
    assert listed["data"][1]["id"] == agent_row["id"]
    drain_with_stub()

    # Invalid scope value is a validation error.
    r = client.post(
        f"{CAPABILITIES}/proposals/{pids[0]}/install", headers=world.headers,
        json={"remember_source": "everyone"},
    )
    assert r.status_code == 422

    # ── own rows only ─────────────────────────────────────────────────
    _, stranger_h = make_developer(client, h)
    assert list_trusted_sources(client, stranger_h)["data"] == []
    assert client.get(f"{CAPABILITIES}/trusted-sources").status_code in (401, 403)


def test_can_remember_source_agrees_with_the_install_rule_for_every_policy_and_trust(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    """3 policies x 3 trusts: ``can_remember_source`` is true only for an admin
    marketplace under ``auto_allowed``; wherever it is false, install with
    ``remember_source`` is 422 ``source_not_trustable`` and changes nothing."""
    h = superuser_token_headers
    world = capability_world(client, db, h)
    tag = _tag()
    plugin = f"admin-{tag}"
    market = plugin_marketplace(client, h, {plugin: {}}, plugin_files(plugin))
    plugins = plugins_by_name(discover_plugins(client, h, marketplace_id=market["id"]))
    _, pub_h = make_developer(client, h)
    skill = f"cat-{tag}"
    publish_skill_package(client, pub_h, skill, visibility="public")
    skill_ref = search_capabilities(client, world.headers, q=skill)["data"][0]["ref"]
    mcp = create_mcp_entry(client, h, mcp_http_body(f"pub-{tag}"))

    by_trust = {
        "admin": agent_propose(client, world, _ref(plugins[plugin]))["proposal_id"],
        "catalog": agent_propose(client, world, skill_ref)["proposal_id"],
        "public": agent_propose(client, world, f"core-mcp-directory:{mcp['id']}")["proposal_id"],
    }
    for trust, pid in by_trust.items():
        row = get_proposal(client, world.headers, pid)
        assert row["state"] == "proposed" and row["item"]["source"]["trust"] == trust

    for policy in ("off", "propose", "auto_allowed"):
        set_agent_proposals(client, h, policy)
        for trust, pid in by_trust.items():
            expected = policy == "auto_allowed" and trust == "admin"
            row = get_proposal(client, world.headers, pid)
            assert row["can_remember_source"] is expected, (policy, trust)
            if not expected:
                for scope in ("agent", "user"):
                    r = proposal_action(
                        client, world.headers, pid, "install",
                        json={"remember_source": scope}, expected_status=422,
                    )
                    assert r.json()["detail"]["code"] == "source_not_trustable", (policy, trust)
                assert get_proposal(client, world.headers, pid)["state"] == "proposed"
    assert list_trusted_sources(client, world.headers)["count"] == 0

    # The one true case installs and saves the row.
    accepted = proposal_action(
        client, world.headers, by_trust["admin"], "install", json={"remember_source": "agent"},
    ).json()
    assert accepted["state"] == "installing"
    drain_with_stub()
    assert list_trusted_sources(client, world.headers)["count"] == 1
    # Without remember_source the other sources still install by click.
    assert proposal_action(client, world.headers, by_trust["catalog"], "install").json()["state"] == "installing"


def test_policy_reflects_server_config_and_delete_revokes_and_agent_delete_cascades(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    h = superuser_token_headers
    world = capability_world(client, db, h)
    tag = _tag()
    names = [f"d{i}-{tag}" for i in range(2)]
    files: dict[str, str] = {}
    for n in names:
        files.update(plugin_files(n))
    market = plugin_marketplace(client, h, {n: {} for n in names}, files)
    plugins = plugins_by_name(discover_plugins(client, h, marketplace_id=market["id"]))
    pids = [agent_propose(client, world, _ref(plugins[n]))["proposal_id"] for n in names]
    proposal_action(client, world.headers, pids[0], "install", json={"remember_source": "agent"})
    proposal_action(client, world.headers, pids[1], "install", json={"remember_source": "user"})
    drain_with_stub()
    rows = {r["scope"]: r for r in list_trusted_sources(client, world.headers)["data"]}
    assert set(rows) == {"agent", "user"}

    # ── policy follows the server; rows stay listed ───────────────────
    for value in ("propose", "off", "auto_allowed"):
        set_agent_proposals(client, h, value)
        listed = list_trusted_sources(client, world.headers)
        assert listed["policy"] == {"agent_proposals": value}
        assert listed["count"] == 2

    # ── delete guards ─────────────────────────────────────────────────
    _, stranger_h = make_developer(client, h)
    url = f"{CAPABILITIES}/trusted-sources"
    assert client.delete(f"{url}/{rows['user']['id']}", headers=stranger_h).status_code == 404
    assert client.delete(f"{url}/{uuid.uuid4()}", headers=world.headers).status_code == 404
    assert list_trusted_sources(client, world.headers)["count"] == 2

    r = client.delete(f"{url}/{rows['user']['id']}", headers=world.headers)
    assert r.status_code == 204 and r.content == b""
    assert [x["id"] for x in list_trusted_sources(client, world.headers)["data"]] == [rows["agent"]["id"]]
    assert client.delete(f"{url}/{rows['user']['id']}", headers=world.headers).status_code == 404

    # ── agent delete cascades its agent-scope rows ────────────────────
    proposal_action(client, world.headers, pids[0], "undo", expected_status=409)  # not auto
    # Recreate a user-scope row from a fresh proposal on a second marketplace.
    other = f"o-{tag}"
    other_market = plugin_marketplace(client, h, {other: {}}, plugin_files(other))
    other_plugin = plugins_by_name(discover_plugins(client, h, marketplace_id=other_market["id"]))[other]
    pid = agent_propose(client, world, _ref(other_plugin))["proposal_id"]
    proposal_action(client, world.headers, pid, "install", json={"remember_source": "user"})
    drain_with_stub()
    assert list_trusted_sources(client, world.headers)["count"] == 2

    r = client.delete(f"{API}/agents/{world.agent_id}", headers=world.headers)
    assert r.status_code == 200, r.text
    drain_with_stub()
    remaining = list_trusted_sources(client, world.headers)["data"]
    assert [(x["scope"], x["source_id"]) for x in remaining] == [
        ("user", f"marketplace:{other_market['id']}"),
    ]


def test_post_trusted_source_is_idempotent_filters_by_agent_and_refuses_bad_input(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    h = superuser_token_headers
    world = capability_world(client, db, h)
    tag = _tag()
    plugin = f"post-{tag}"
    market = plugin_marketplace(client, h, {plugin: {}}, plugin_files(plugin))
    market_name = get_marketplace(client, h, market["id"])["name"]
    source_id = f"marketplace:{market['id']}"
    url = f"{CAPABILITIES}/trusted-sources"

    body = {"scope": "agent", "agent_id": world.agent_id, "source_id": source_id}
    r = client.post(url, headers=world.headers, json=body)
    assert r.status_code == 201, r.text
    row = r.json()
    assert row["scope"] == "agent" and row["agent_id"] == world.agent_id
    assert row["source_id"] == source_id and row["source_name"] == market_name
    again = client.post(url, headers=world.headers, json=body)
    assert again.status_code == 200 and again.json()["id"] == row["id"]

    user = client.post(url, headers=world.headers, json={"scope": "user", "source_id": source_id})
    assert user.status_code == 201 and user.json()["agent_id"] is None
    assert list_trusted_sources(client, world.headers)["count"] == 2

    # ?agent_id= returns that agent's rows plus the user-scope rows.
    r = client.get(url, headers=world.headers, params={"agent_id": world.agent_id})
    assert {x["id"] for x in r.json()["data"]} == {row["id"], user.json()["id"]}
    r = client.get(url, headers=world.headers, params={"agent_id": str(uuid.uuid4())})
    assert [x["id"] for x in r.json()["data"]] == [user.json()["id"]]

    # Not trustable: unknown marketplace and non-marketplace sources.
    for bad in (f"marketplace:{uuid.uuid4()}", "core-catalog", "core-mcp-directory"):
        r = client.post(url, headers=world.headers, json={"scope": "user", "source_id": bad})
        assert r.status_code == 400 and r.json()["detail"]["code"] == "source_not_trustable", bad

    # An agent that isn't the caller's.
    _, stranger_h = make_developer(client, h)
    r = client.post(url, headers=stranger_h, json=body)
    assert r.status_code == 404

    # Policy gate.
    try:
        set_agent_proposals(client, h, "propose")
        r = client.post(url, headers=world.headers, json={"scope": "user", "source_id": source_id})
        assert r.status_code == 403
    finally:
        set_agent_proposals(client, h, "auto_allowed")
