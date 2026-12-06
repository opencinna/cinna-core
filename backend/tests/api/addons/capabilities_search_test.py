"""Capability search (docs/plans/capability_discovery_plan.md §1, §10.1, §10.2).

``GET /capabilities/search`` and ``/resolve`` (user token) and the agent's
``POST /agent/capabilities/search`` (env token) over the addons directory.

Scenarios:
  1. Ranking: a query is split into tokens (stopwords and 1-char tokens
     dropped); an entry hit by more tokens ranks first within a tier; a tag hit
     is found by a multi-word query; a single token ranks exactly as
     ``/addons/directory?search=`` (minus rows search never returns). kinds,
     limit and input validation.
  2. Visibility / runnable: a private marketplace and a banned MCP entry are
     absent; pending and unsupported plugins are absent; a bearer and a stdio
     MCP entry are absent on ``cloud`` and the bearer one is present on
     ``desktop``. ``resolve`` follows the same rule (404 ``not_found``).
  3. ``installed_state`` + ``actions`` with ``agent_id`` (not installed, installed
     with a pending placeholder, installed and set up), ``null`` without it;
     ``source`` per source type; another user's agent -> 404.
  4. The env route: answers 200 ``no-store``; a session of another agent, an
     unknown session and a bad body are tool errors; agent A's env reads A's
     installed state only.

Unit coverage of the env client / bridge: tests/unit/test_cinna_capabilities_parity.py.
"""
import json
import uuid

from fastapi.testclient import TestClient
from sqlmodel import Session

from tests.api.catalog.catalog_helpers import publish_skill_package
from tests.utils.addons import (
    create_mcp_entry,
    directory_names,
    get_directory,
    mcp_http_body,
    set_mcp_access,
)
from tests.utils.capabilities import (
    AGENT_CAPABILITIES,
    CAPABILITIES,
    agent_search,
    capability_world,
    create_a2a_connector,
    plugin_files,
    plugin_marketplace,
    publish_catalog_agent,
    row_named,
    search_capabilities,
)
from tests.utils.credential import update_credential
from tests.utils.knowledge_article import (
    connected_knowledge_source,
    insert_knowledge_article,
    patched_query_embedding,
)
from tests.utils.llm_plugin import (
    cinna_plugin_files,
    claude_repo,
    create_marketplace,
    discover_plugins,
    get_marketplace,
    install_agent_plugin,
    plugins_by_name,
    stubbed_plugin_fetch,
    sync_marketplace,
)
from tests.utils.skill_catalog import make_agent_with_env, make_developer


def _tok() -> str:
    # Letters only: the tokenizer splits on punctuation and underscores.
    return "zq" + "".join(c for c in uuid.uuid4().hex if c.isalpha())[:4] + "x"


def _names(payload: dict) -> list[str]:
    return [row["name"] for row in payload["data"]]


def _slug(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def test_search_ranks_per_token_and_matches_the_directory_for_one_token(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. Crafted MCP set around token T: exact name, name prefix, title, tag,
       description; a second token U on the prefix entry and the tag entry.
    2. Single token T: the directory's order, filtered to what search returns.
    3. "connect the T integration": stopwords dropped, same order as T.
    4. "T U": an entry hit by both tokens ranks first within its tier.
    5. A multi-word query whose only hit is a tag finds the tagged entry.
    6. kinds / limit filters, validation errors, unauthenticated.
    """
    h = superuser_token_headers
    t, u, tag_only = _tok(), _tok(), _tok()
    exact, prefix = t, f"{t}-extra"
    n_title, n_tag, n_desc = _slug("aa"), _slug("bb"), _slug("cc")
    create_mcp_entry(client, h, mcp_http_body(exact))
    create_mcp_entry(client, h, mcp_http_body(prefix, description=f"mentions {u}"))
    create_mcp_entry(client, h, mcp_http_body(n_title, title=f"The {t} thing"))
    create_mcp_entry(client, h, mcp_http_body(n_tag, categories=[t, u, tag_only]))
    create_mcp_entry(client, h, mcp_http_body(n_desc, description=f"mentions {t} here"))
    create_mcp_entry(client, h, mcp_http_body(_slug("nomatch")))
    # An unsupported plugin named after T: in the directory, never in search.
    bad = f"{t}-plug"
    with stubbed_plugin_fetch({"https://github.com/acme/cap-empty.git": {"README.md": "x"}}):
        market = create_marketplace(client, h, url=f"https://github.com/example/{_slug('m')}.git")
        sync_marketplace(
            client, h, market["id"],
            populate=claude_repo([{
                "name": bad, "description": "d",
                "source": {"source": "url", "url": "https://github.com/acme/cap-empty.git", "sha": "3" * 40},
            }]),
        )

    # ── Phase 1: one token == the directory order (search rows only) ──
    directory = get_directory(client, h, search=t)
    assert bad in directory_names(directory)
    expected = [n for n in directory_names(directory) if n != bad]
    assert expected == [exact, prefix, n_title, n_tag, n_desc]
    single = search_capabilities(client, h, q=t)
    assert _names(single) == expected
    assert single["count"] == 5
    assert single["policy"] == {"agent_proposals": "auto_allowed"}
    row = single["data"][0]
    assert row["ref"].startswith("core-mcp-directory:")
    assert row["kind"] == "mcp" and row["installed_state"] is None
    assert row["actions"] == ["connect"]
    assert row["adds"] == [{"type": "mcp_server", "name": exact, "transport": "http"}]

    # ── Phase 2: stopwords and short tokens are dropped ───────────────
    assert _names(search_capabilities(client, h, q=f"connect the {t} integration a")) == expected

    # ── Phase 3: best tier first, then more tokens hit ────────────────
    # "T U": the best tier over the tokens decides first.
    assert _names(search_capabilities(client, h, q=f"{t} {u}")) == expected
    # U alone: the tag hit (tier 3) before the description hit (tier 4).
    assert _names(search_capabilities(client, h, q=u)) == [n_tag, prefix]
    # Same tier: the entry hit by two tokens beats the one hit by one, even
    # though title order alone would put it second.
    v, w = _tok(), _tok()
    first_by_title, two_tokens = _slug("aa"), _slug("zz")
    create_mcp_entry(client, h, mcp_http_body(first_by_title, categories=[v]))
    create_mcp_entry(client, h, mcp_http_body(two_tokens, categories=[v, w]))
    assert _names(search_capabilities(client, h, q=v)) == [first_by_title, two_tokens]
    assert _names(search_capabilities(client, h, q=f"{v} {w}")) == [two_tokens, first_by_title]

    # ── Phase 4: a multi-word agent query finds a tag hit ─────────────
    assert _names(search_capabilities(client, h, q=f"erp {tag_only} login")) == [n_tag]
    assert _names(search_capabilities(client, h, q=f"{_tok()} {_tok()}")) == []

    # ── Phase 5: filters and validation ───────────────────────────────
    assert _names(search_capabilities(client, h, q=t, limit=2)) == [exact, prefix]
    assert search_capabilities(client, h, q=t, kinds="plugin,skill")["data"] == []
    assert _names(search_capabilities(client, h, q=t, kinds="mcp")) == expected
    bad_kinds = search_capabilities(client, h, q=t, kinds="plugin,nope", expected_status=422)
    assert bad_kinds["detail"]["code"] == "invalid_input"
    search_capabilities(client, h, expected_status=422)  # q is required
    search_capabilities(client, h, q="", expected_status=422)
    search_capabilities(client, h, q="x" * 201, expected_status=422)
    search_capabilities(client, h, q=t, limit=0, expected_status=422)
    search_capabilities(client, h, q=t, limit=51, expected_status=422)
    search_capabilities(client, h, q=t, runs_on="phone", expected_status=422)
    assert client.get(f"{CAPABILITIES}/search", params={"q": t}).status_code in (401, 403)


def test_search_hides_invisible_and_non_runnable_rows_and_resolve_agrees(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. A developer sees a public-discovery plugin but not a private marketplace's.
    2. A banned MCP entry disappears; unbanned it is back.
    3. A pending plugin (fetch keeps failing) is never returned.
    4. A bearer-auth and a stdio MCP entry are not cloud-runnable; on desktop
       the bearer entry is returned.
    5. resolve: a visible row; 404 not_found for hidden, non-runnable, unknown
       and malformed refs.
    """
    h = superuser_token_headers
    _, dev_h = make_developer(client, h)
    t = _tok()
    shown, hidden, pending = f"{t}-shown", f"{t}-hidden", f"{t}-pending"
    plugin_marketplace(client, h, {shown: {}}, plugin_files(shown))
    plugin_marketplace(client, h, {hidden: {}}, plugin_files(hidden), public_discovery=False)
    ext_url = "https://github.com/acme/cap-pending.git"
    with stubbed_plugin_fetch({}) as fetch:
        fetch.fail_urls.add(ext_url)
        market = create_marketplace(client, h, url=f"https://github.com/example/{_slug('p')}.git")
        sync_marketplace(
            client, h, market["id"],
            populate=claude_repo([{
                "name": pending, "description": "d",
                "source": {"source": "url", "url": ext_url, "sha": "1" * 40},
            }]),
        )
    banned = create_mcp_entry(client, h, mcp_http_body(f"{t}-banned"))
    create_mcp_entry(client, h, mcp_http_body(
        f"{t}-bearer", auth="bearer", env=[{"name": "API_KEY", "secret": True, "description": "k"}],
    ))
    create_mcp_entry(client, h, {
        "name": f"{t}-stdio", "title": "Stdio", "transport": "stdio",
        "package": {"registry": "npm", "name": "@acme/server", "version": "1.0.0"},
    })
    set_mcp_access(client, h, banned["id"], "banned", reason="no")

    # ── Phase 1-4: cloud search ───────────────────────────────────────
    cloud = search_capabilities(client, dev_h, q=t)
    assert _names(cloud) == [shown]
    shown_row = cloud["data"][0]
    assert shown_row["kind"] == "plugin" and shown_row["actions"] == ["install"]
    assert {"type": "command", "name": "go", "transport": None} in shown_row["adds"]
    # The marketplace owner (superuser) sees the private one too.
    assert set(_names(search_capabilities(client, h, q=t))) == {shown, hidden}

    desktop = _names(search_capabilities(client, dev_h, q=t, runs_on="desktop"))
    assert f"{t}-bearer" in desktop and shown in desktop
    assert hidden not in desktop and pending not in desktop and f"{t}-banned" not in desktop

    set_mcp_access(client, h, banned["id"], "default")
    assert f"{t}-banned" in _names(search_capabilities(client, dev_h, q=t))

    # ── Phase 5: resolve ──────────────────────────────────────────────
    r = client.get(f"{CAPABILITIES}/resolve", headers=dev_h, params={"ref": shown_row["ref"]})
    assert r.status_code == 200, r.text
    assert r.json() == shown_row
    bearer_ref = row_named(search_capabilities(client, dev_h, q=t, runs_on="desktop"), f"{t}-bearer")["ref"]
    r = client.get(f"{CAPABILITIES}/resolve", headers=dev_h, params={"ref": bearer_ref, "runs_on": "desktop"})
    assert r.status_code == 200 and r.json()["name"] == f"{t}-bearer"
    hidden_ref = row_named(search_capabilities(client, h, q=t), hidden)["ref"]
    for ref in (bearer_ref, hidden_ref, f"core-marketplace:{uuid.uuid4()}", "nonsense"):
        r = client.get(f"{CAPABILITIES}/resolve", headers=dev_h, params={"ref": ref})
        assert r.status_code == 404, (ref, r.text)
        assert r.json()["detail"]["code"] == "not_found"


def test_installed_state_actions_and_source_per_source_type(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. A marketplace with a plain plugin and a plugin declaring an api_token
       slot; a public catalog skill; an MCP entry.
    2. With agent_id: all not_installed (install / connect actions); source
       per type (marketplace = admin, catalog, mcp_directory = public).
    3. Install both plugins: the plain one is installed (no actions), the slot
       one installed_needs_setup (finish_setup). Fill the placeholder ->
       installed.
    4. Without agent_id: installed_state null.
    5. Another user's agent and an unknown agent -> 404.
    """
    h = superuser_token_headers
    world = capability_world(client, db, h)
    t = _tok()
    plain, slotted = f"{t}-plain", f"{t}-slotted"
    slot = f"slot-{t}.example.com"
    files = {**plugin_files(plain), **cinna_plugin_files(slotted, [{"slot": slot, "type": "api_token"}])}
    market = plugin_marketplace(client, h, {plain: {}, slotted: {}}, files)
    market_name = get_marketplace(client, h, market["id"])["name"]
    plugins = plugins_by_name(discover_plugins(client, h, marketplace_id=market["id"]))
    _, pub_h = make_developer(client, h)
    skill = f"{t}-skill"
    publish_skill_package(client, pub_h, skill, visibility="public")
    create_mcp_entry(client, h, mcp_http_body(f"{t}-mcp"))

    # ── Phase 2: nothing installed ────────────────────────────────────
    payload = search_capabilities(client, world.headers, q=t, agent_id=world.agent_id)
    rows = {row["name"]: row for row in payload["data"]}
    assert set(rows) == {plain, slotted, skill, f"{t}-mcp"}
    for name in (plain, slotted, skill):
        assert rows[name]["installed_state"] == "not_installed"
        assert rows[name]["actions"] == ["install"]
    assert rows[f"{t}-mcp"]["installed_state"] == "not_installed"
    assert rows[f"{t}-mcp"]["actions"] == ["connect"]
    assert rows[plain]["ref"] == f"core-marketplace:{plugins[plain]['id']}"
    assert rows[plain]["source"] == {
        "type": "marketplace", "id": f"marketplace:{market['id']}", "name": market_name, "trust": "admin",
    }
    assert rows[skill]["ref"].startswith("core-catalog:")
    assert rows[skill]["source"] == {
        "type": "catalog", "id": "core-catalog", "name": "Skills catalog", "trust": "catalog",
    }
    assert rows[f"{t}-mcp"]["source"] == {
        "type": "mcp_directory", "id": "core-mcp-directory", "name": "MCP directory", "trust": "public",
    }
    assert rows[slotted]["requires"]["credentials"][0]["slot"] == slot

    # ── Phase 3: installed / installed_needs_setup / filled ──────────
    install_agent_plugin(client, world.headers, world.agent_id, plugins[plain]["id"])
    installed = install_agent_plugin(client, world.headers, world.agent_id, plugins[slotted]["id"])
    [placeholder] = [p for p in installed["credential_provisioning"] if p["slot"] == slot]
    rows = {
        row["name"]: row
        for row in search_capabilities(client, world.headers, q=t, agent_id=world.agent_id)["data"]
    }
    assert (rows[plain]["installed_state"], rows[plain]["actions"]) == ("installed", [])
    assert (rows[slotted]["installed_state"], rows[slotted]["actions"]) == (
        "installed_needs_setup", ["finish_setup"],
    )
    assert rows[skill]["installed_state"] == "not_installed"

    update_credential(
        client, world.headers, placeholder["credential_id"],
        credential_data={
            "api_token_type": "bearer",
            "api_token_template": "Authorization: Bearer {TOKEN}",
            "api_token": "filled",
        },
    )
    row = row_named(search_capabilities(client, world.headers, q=slotted, agent_id=world.agent_id), slotted)
    assert (row["installed_state"], row["actions"]) == ("installed", [])

    # ── Phase 4: no agent -> null ─────────────────────────────────────
    for row in search_capabilities(client, world.headers, q=t)["data"]:
        assert row["installed_state"] is None

    # ── Phase 5: agent guards ─────────────────────────────────────────
    _, stranger_h = make_developer(client, h)
    search_capabilities(client, stranger_h, q=t, agent_id=world.agent_id, expected_status=404)
    search_capabilities(client, world.headers, q=t, agent_id=str(uuid.uuid4()), expected_status=404)
    r = client.get(
        f"{CAPABILITIES}/resolve", headers=stranger_h,
        params={"ref": rows[plain]["ref"], "agent_id": world.agent_id},
    )
    assert r.status_code == 404


def test_env_route_checks_the_session_and_reads_only_its_own_agent(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. Agent A's env searches: rows with A's installed state, no policy key.
    2. A plugin installed on agent B only: A's env sees not_installed, B's env installed.
    3. A's env with B's session, an unknown session -> invalid_session (HTTP 200).
    4. A bad body -> invalid_input (HTTP 200); no token -> rejected.
    """
    h = superuser_token_headers
    a = capability_world(client, db, h)
    b = capability_world(client, db, h)
    t = _tok()
    name = f"{t}-env"
    market = plugin_marketplace(client, h, {name: {}}, plugin_files(name))
    plugin = plugins_by_name(discover_plugins(client, h, marketplace_id=market["id"]))[name]
    install_agent_plugin(client, b.headers, b.agent_id, plugin["id"])

    # ── Phase 1-2 ─────────────────────────────────────────────────────
    result = agent_search(client, a, t)
    assert set(result) == {"data", "count", "warnings"}
    assert [r["name"] for r in result["data"]] == [name] and result["count"] == 1
    assert result["data"][0]["installed_state"] == "not_installed"
    assert agent_search(client, b, t)["data"][0]["installed_state"] == "installed"
    assert agent_search(client, a, t, kinds=["skill"])["data"] == []

    # ── Phase 3: session checks ───────────────────────────────────────
    for session_id in (b.session_id, str(uuid.uuid4())):
        body = agent_search(client, a, t, session_id=session_id)
        assert body["error"]["code"] == "invalid_session", body

    # ── Phase 4: input faults ─────────────────────────────────────────
    for bad in ({"session_id": a.session_id}, {"session_id": a.session_id, "q": ""},
                {"session_id": a.session_id, "q": t, "kinds": ["nope"]},
                {"session_id": a.session_id, "q": t, "limit": 99},
                {"session_id": "not-a-uuid", "q": t}):
        r = client.post(f"{AGENT_CAPABILITIES}/search", headers=a.env_headers, json=bad)
        assert r.status_code == 200, r.text
        assert r.json()["error"]["code"] == "invalid_input", (bad, r.json())
        assert r.headers["Cache-Control"] == "no-store"
    r = client.post(f"{AGENT_CAPABILITIES}/search", json={"session_id": a.session_id, "q": t})
    assert r.status_code in (401, 403)
    # A user token is not an env token.
    r = client.post(f"{AGENT_CAPABILITIES}/search", headers=a.headers, json={"session_id": a.session_id, "q": t})
    assert r.status_code in (401, 403)


# ── Phase 2 (docs/plans/capability_discovery_p2_plan.md §2, §7, §12 T1) ──────


def test_knowledge_rows_join_when_named_or_for_long_queries_and_fail_soft(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. No accessible source: a long query makes no embedding call, no warning.
    2. ``kinds=knowledge,agent`` is accepted; an unknown kind's 422 lists all five.
    3. Knowledge joins when named, or with kinds omitted and q >= 3 chars:
       q="ab" and ``kinds=plugin`` make no embedding call.
    4. kinds omitted: at most 3 knowledge rows; named: up to ``limit``.
    5. An embedding failure: ``warnings ["knowledge_unavailable"]``, no
       knowledge rows, the agent row still there.
    """
    h = superuser_token_headers
    _, dev_h = make_developer(client, h)
    t = _tok()
    make_agent_with_env(client, dev_h, f"{t}-helper")

    # ── Phase 1: nothing to search, nothing embedded ──────────────────
    with patched_query_embedding() as embed:
        empty = search_capabilities(client, dev_h, q=f"{t} invoices")
    assert embed.call_count == 0
    assert empty["warnings"] == []
    assert [r["kind"] for r in empty["data"]] == ["agent"]

    source = connected_knowledge_source(client, h)
    articles = [
        insert_knowledge_article(db, source["id"], title=f"Invoice guide {i}") for i in range(4)
    ]

    # ── Phase 2: kinds validation ─────────────────────────────────────
    with patched_query_embedding():
        both = search_capabilities(client, dev_h, q=t, kinds="knowledge,agent")
    assert {r["kind"] for r in both["data"]} == {"knowledge", "agent"}
    bad = search_capabilities(client, dev_h, q=t, kinds="plugin,nope", expected_status=422)
    assert bad["detail"]["code"] == "invalid_input"
    assert "plugin, skill, mcp, knowledge, agent" in bad["detail"]["message"]

    # ── Phase 3: when knowledge joins ─────────────────────────────────
    with patched_query_embedding() as embed:
        short = search_capabilities(client, dev_h, q="ab")
        plugin_only = search_capabilities(client, dev_h, q=f"{t} invoices", kinds="plugin")
        assert embed.call_count == 0
        omitted = search_capabilities(client, dev_h, q=f"{t} invoices")
        assert embed.call_count == 1
        named = search_capabilities(client, dev_h, q="ab", kinds="knowledge")
        assert embed.call_count == 2
    assert all(r["kind"] != "knowledge" for r in short["data"] + plugin_only["data"])

    # ── Phase 4: the cap applies only when kinds is omitted ───────────
    knowledge = [r for r in omitted["data"] if r["kind"] == "knowledge"]
    assert len(knowledge) == 3
    assert {r["ref"] for r in knowledge} <= {f"knowledge:{a}" for a in articles}
    assert omitted["warnings"] == []
    assert sorted(r["ref"] for r in named["data"]) == sorted(f"knowledge:{a}" for a in articles)

    # ── Phase 5: fail-soft ────────────────────────────────────────────
    with patched_query_embedding(fail=True) as embed:
        failed = search_capabilities(client, dev_h, q=f"{t} invoices")
        failed_named = search_capabilities(client, dev_h, q=t, kinds="knowledge")
    assert embed.call_count == 2
    assert failed["warnings"] == ["knowledge_unavailable"]
    assert [r["name"] for r in failed["data"]] == [f"{t}-helper"]
    assert failed_named == {
        "data": [], "count": 0, "policy": failed["policy"], "warnings": ["knowledge_unavailable"],
    }


def test_merge_is_round_robin_and_adds_carry_the_mcp_transport(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. Two directory rows, two agent rows, four knowledge rows for one query:
       directory -> agent -> knowledge in turn, knowledge cut at 3; ``limit``
       cuts the merged list.
    2. ``adds[].transport``: an mcp entry (http), a plugin's MCP components
       (http and stdio), ``null`` on a non-MCP add.
    """
    h = superuser_token_headers
    _, dev_h = make_developer(client, h)
    t = _tok()
    stdio_cfg = {"command": "npx", "args": ["x"]}
    files = {
        **plugin_files(f"{t}-pa", extra={f"plugins/{t}-pa/.mcp.json": json.dumps(
            {"mcpServers": {"web": {"url": "https://web.example.com/mcp"}, "fs": stdio_cfg}}
        )}),
        **plugin_files(f"{t}-pb"),
    }
    plugin_marketplace(client, h, {f"{t}-pa": {}, f"{t}-pb": {}}, files)
    for suffix in ("aa", "ab"):
        make_agent_with_env(client, dev_h, f"{t}-{suffix}")
    source = connected_knowledge_source(client, h)
    for i in range(4):
        insert_knowledge_article(db, source["id"], title=f"Article {i}")

    # ── Phase 1: round-robin ──────────────────────────────────────────
    with patched_query_embedding():
        merged = search_capabilities(client, dev_h, q=t)
        cut = search_capabilities(client, dev_h, q=t, limit=4)
    assert [r["kind"] for r in merged["data"]] == [
        "plugin", "agent", "knowledge", "plugin", "agent", "knowledge", "knowledge",
    ]
    assert cut["data"] == merged["data"][:4] and cut["count"] == 4

    # ── Phase 2: transport ────────────────────────────────────────────
    pa = row_named(merged, f"{t}-pa")
    servers = {a["name"]: a["transport"] for a in pa["adds"] if a["type"] == "mcp_server"}
    assert servers == {"web": "http", "fs": "stdio"}
    assert {"type": "command", "name": "go", "transport": None} in pa["adds"]
    create_mcp_entry(client, h, mcp_http_body(f"{t}-srv"))
    mcp_row = row_named(search_capabilities(client, dev_h, q=t, kinds="mcp"), f"{t}-srv")
    assert mcp_row["adds"] == [{"type": "mcp_server", "name": f"{t}-srv", "transport": "http"}]


def test_resolve_dispatches_each_new_prefix_and_hides_inaccessible_articles(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    """
    ``/resolve`` for ``knowledge:``, ``agent:``, ``agent-connector:`` and
    ``catalog-agent:`` refs; a private article, an unknown article, a bad id
    and another user's agent -> 404 ``not_found``.
    """
    h = superuser_token_headers
    world = capability_world(client, db, h)
    _, other_h = make_developer(client, h)
    t = _tok()
    own_id, _ = make_agent_with_env(client, world.headers, f"{t}-own")
    stranger_agent, _ = make_agent_with_env(client, other_h, f"{t}-stranger")
    public = connected_knowledge_source(client, h)
    private = connected_knowledge_source(client, h, access_level="private")
    visible = insert_knowledge_article(db, public["id"], title=f"{t} visible")
    hidden = insert_knowledge_article(db, private["id"], title=f"{t} hidden")
    shared_id, _ = make_agent_with_env(client, other_h, f"{t}-shared")
    connector = create_a2a_connector(client, other_h, shared_id, allowed_user_ids=[world.owner_id])
    bundle_id = publish_catalog_agent(client, other_h, f"{t}-catalog")

    def resolve(ref: str, status: int = 200, **params) -> dict:
        r = client.get(f"{CAPABILITIES}/resolve", headers=world.headers, params={"ref": ref, **params})
        assert r.status_code == status, (ref, r.text)
        return r.json()

    knowledge = resolve(f"knowledge:{visible}")
    assert knowledge["kind"] == "knowledge" and knowledge["title"] == f"{t} visible"
    own = resolve(f"agent:{own_id}", agent_id=world.agent_id)
    assert own["agent"]["sub_kind"] == "own_agent" and own["actions"] == ["delegate"]
    shared = resolve(f"agent-connector:{connector['id']}", agent_id=world.agent_id)
    assert shared["agent"]["sub_kind"] == "discoverable_agent"
    assert (shared["installed_state"], shared["actions"]) == ("not_installed", ["connect"])
    catalog = resolve(f"catalog-agent:{bundle_id}")
    assert catalog["agent"] == {
        "sub_kind": "catalog_agent", "agent_id": None, "bundle_id": bundle_id, "connector_id": None,
    }
    assert catalog["actions"] == ["install_agent"]

    for ref in (
        f"knowledge:{hidden}", f"knowledge:{uuid.uuid4()}", "knowledge:not-a-uuid",
        f"agent:{stranger_agent}", "agent:not-a-uuid", f"agent-connector:{uuid.uuid4()}",
        f"catalog-agent:{uuid.uuid4().hex}",
    ):
        assert resolve(ref, 404)["detail"]["code"] == "not_found", ref
    # The proposing agent itself is never a delegation target.
    assert resolve(f"agent:{world.agent_id}", 404, agent_id=world.agent_id)["detail"]["code"] == "not_found"
