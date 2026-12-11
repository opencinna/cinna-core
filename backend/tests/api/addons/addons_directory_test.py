"""K3 — ``GET /addons/directory``: one index over every addon source.

Scenarios:
  1. Union: a catalog skill, a skills-format marketplace skill, a claude plugin
     and an MCP entry come back with the right ``kind`` / ``ref.source`` /
     ``install``; a pending plugin has no ``install``; policy is all true; the
     ETag header and ``Cache-Control`` are set.
  2. Visibility: a private catalog skill is absent for a stranger and present
     for the publisher and a grantee; a marketplace that is not
     ``public_discovery`` is absent for a non-owner superuser (no bypass);
     user A's cached index is never served to user B.
  3. Ranking on a crafted set: exact > prefix > title > tag/category >
     description, an unsupported entry after a ready one in its tier.
  4. Filters: kind, source, category, skip/limit (count is the total),
     ``runs_on=desktop`` drops a skill needing a cloud-only credential type.
  5. ETag: 304 on ``If-None-Match``; the ETag is stable on a repeat and changes
     at once after an MCP write, an MCP import, a ban and a marketplace sync.
  6. Marketplace plugin ``requires.credentials``: deduped, plugin description
     wins, ``source`` set, ``oauth_app`` resolved / null when none or disabled;
     catalog rows unchanged; an OAuth app edit moves the ETag
     (docs/plans/plugin_credential_slots_plan.md §2, T5).
  7. Plugin requirements (docs/plans/plugin-requirements.md §2.2 / §3, T3):
     a plugin row serves ``requires.repositories`` / ``requires.mcp`` exactly;
     catalog, MCP and no-manifest rows serve ``[]``; a sync that adds a need
     moves the ETag, one that changes nothing does not; a row stored before
     this feature keeps its credentials and installs as before.
"""
import uuid

from fastapi.testclient import TestClient
from sqlmodel import Session

from tests.api.catalog.catalog_helpers import make_person, publish_skill_package
from tests.utils.addons import (
    DIRECTORY_URL,
    create_mcp_entry,
    directory_entry,
    directory_names,
    get_directory,
    import_mcp_index,
    mcp_http_body,
    opencinna_server,
    set_mcp_access,
)
from tests.utils.llm_plugin import (
    claude_repo,
    create_marketplace,
    discover_plugins,
    install_agent_plugin,
    make_components_pre_needs,
    plugins_by_name,
    stubbed_plugin_fetch,
    sync_marketplace,
)
from tests.utils.marketplace_skills import (
    create_second_superuser,
    new_skills_marketplace,
    skills_repo,
)
from tests.utils.skill_catalog import (
    add_skill_package_grant,
    make_agent_with_env,
    make_developer,
    publish_skill,
    write_skill_with_credentials,
)
from tests.utils.user import create_random_user_with_headers

EXT_URL = "https://github.com/acme/dir-ext.git"


def _slug(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _local_entry(name: str, **extra) -> dict:
    return {"name": name, "description": f"{name} plugin", "source": f"./plugins/{name}", **extra}


def _plugin_market(client, headers, entries, files, *, public_discovery=True, tag=None) -> dict:
    market = create_marketplace(
        client,
        headers,
        url=f"https://github.com/example/dir-{tag or uuid.uuid4().hex[:8]}.git",
        public_discovery=public_discovery,
    )
    sync_marketplace(client, headers, market["id"], populate=claude_repo(entries, files))
    return market


def _etag(client, headers, **params) -> str:
    r = client.get(DIRECTORY_URL, headers=headers, params=params)
    assert r.status_code == 200, r.text
    assert r.headers["ETag"] == r.json()["etag"]
    return r.json()["etag"]


def test_directory_unions_every_source_with_kind_ref_and_install(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. Publish a public catalog skill; sync a skills marketplace, a claude
       marketplace (ready plugin + an external plugin whose fetch keeps failing
       = pending), add an MCP entry.
    2. The directory lists all of them with the right kind / source / install.
    """
    h = superuser_token_headers
    dev = make_person(client, h)
    viewer_headers = create_random_user_with_headers(client)[1]

    cat_name = _slug("cat-skill")
    publish_skill_package(client, dev.headers, cat_name, visibility="public")
    mkt = new_skills_marketplace(client, h, skills_repo(("mkt-alpha",), broken=()))
    plug_name, pend_name = _slug("plug"), _slug("pend")
    ext_entry = {
        "name": pend_name,
        "description": "external",
        "source": {"source": "url", "url": EXT_URL, "sha": "1" * 40},
    }
    with stubbed_plugin_fetch({}) as fetch:
        fetch.fail_urls.add(EXT_URL)
        _plugin_market(
            client,
            h,
            [_local_entry(plug_name), ext_entry],
            {f"plugins/{plug_name}/commands/go.md": "# go"},
        )
    mcp_name = _slug("mcp")
    create_mcp_entry(client, h, mcp_http_body(mcp_name))

    # A plain user sees every source.
    payload = get_directory(client, viewer_headers)
    assert payload["count"] == len(payload["data"])
    assert payload["policy"] == {
        "external_directories": True,
        "custom_mcp": True,
        "plugin_hooks": True,
        "stdio_mcp": True,
        "agent_proposals": "auto_allowed",
    }

    cat = directory_entry(payload, cat_name)
    assert cat["kind"] == "skill" and cat["ref"]["source"] == "core-catalog"
    assert cat["status"] == "ready"
    assert cat["install"]["archive_path"].endswith("/download")

    mkt_skill = directory_entry(payload, "mkt-alpha")
    assert mkt_skill["kind"] == "skill" and mkt_skill["ref"]["source"] == "core-marketplace"
    assert mkt_skill["status"] == "ready"
    assert "/llm-plugins/plugins/" in mkt_skill["install"]["archive_path"]
    assert mkt_skill["install"]["archive_path"].endswith(
        f"sha256={mkt_skill['digest'].removeprefix('sha256:')}"
    )

    plug = directory_entry(payload, plug_name)
    assert plug["kind"] == "plugin" and plug["ref"]["source"] == "core-marketplace"
    assert plug["status"] == "ready" and plug["components"]["commands"] == ["go"]
    assert plug["install"]["archive_path"]

    pend = directory_entry(payload, pend_name)
    assert pend["kind"] == "plugin"
    assert pend["status"] == "pending"
    assert pend["install"] is None

    mcp = directory_entry(payload, mcp_name)
    assert mcp["kind"] == "mcp" and mcp["ref"]["source"] == "core-mcp-directory"
    assert mcp["install"]["mcp"]["transport"] == "http"
    assert mcp["install"]["mcp"]["url"] == f"https://{mcp_name}.example.com/mcp"

    r = client.get(DIRECTORY_URL, headers=viewer_headers)
    assert r.headers["ETag"] == payload["etag"]
    assert "private" in r.headers["Cache-Control"] and "no-cache" in r.headers["Cache-Control"]

    # Unauthenticated callers are refused.
    assert client.get(DIRECTORY_URL).status_code in (401, 403)
    assert mkt["id"]


def test_directory_visibility_is_per_caller_and_never_cross_served(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. A private catalog skill is the publisher's alone; a ``users`` skill is
       hidden from a stranger and from the grantee until the grant lands.
    2. A non-public_discovery marketplace: its owner sees it, a second
       superuser does not.
    3. The cache keyed per user never leaks one user's index to another.
    """
    h = superuser_token_headers
    owner = make_person(client, h)
    stranger = make_person(client, h)
    grantee = make_person(client, h)

    priv = _slug("priv-skill")
    publish_skill_package(client, owner.headers, priv, visibility="private")
    shared = _slug("shared-skill")
    package = publish_skill_package(client, owner.headers, shared, visibility="users")

    hidden_plug = _slug("hidden-plug")
    _plugin_market(
        client, h, [_local_entry(hidden_plug)],
        {f"plugins/{hidden_plug}/commands/x.md": "#"}, public_discovery=False,
    )
    _, other_super_headers = create_second_superuser(client, h)

    # Warm the owner's cache first, then ask as others: a keyed cache must not leak.
    assert priv in directory_names(get_directory(client, owner.headers))
    assert hidden_plug in directory_names(get_directory(client, h))

    assert priv not in directory_names(get_directory(client, stranger.headers))
    assert priv not in directory_names(get_directory(client, grantee.headers))
    assert shared in directory_names(get_directory(client, owner.headers))
    assert shared not in directory_names(get_directory(client, grantee.headers))
    assert hidden_plug not in directory_names(get_directory(client, other_super_headers))
    assert hidden_plug not in directory_names(get_directory(client, owner.headers))

    add_skill_package_grant(client, owner.headers, package["package_uuid"], grantee.email)
    assert shared in directory_names(get_directory(client, grantee.headers))
    assert priv not in directory_names(get_directory(client, grantee.headers))
    assert shared not in directory_names(get_directory(client, stranger.headers))


def test_directory_ranking_and_filters(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    Crafted set around one token: exact name, name prefix (ready MCP before an
    unsupported plugin), title, category tag, description. Then filters.
    """
    h = superuser_token_headers
    tok = "zq" + uuid.uuid4().hex[:6]
    n_title, n_tag, n_desc = _slug("aa"), _slug("bb"), _slug("cc")
    create_mcp_entry(client, h, mcp_http_body(tok))
    create_mcp_entry(client, h, mcp_http_body(f"{tok}-extra"))
    create_mcp_entry(client, h, mcp_http_body(n_title, title=f"The {tok} thing"))
    create_mcp_entry(client, h, mcp_http_body(n_tag, categories=[tok]))
    create_mcp_entry(client, h, mcp_http_body(n_desc, description=f"mentions {tok} here"))
    create_mcp_entry(client, h, mcp_http_body(_slug("nomatch")))

    bad_name = f"{tok}-plug"
    with stubbed_plugin_fetch({"https://github.com/acme/dir-empty.git": {"README.md": "nothing"}}):
        _plugin_market(
            client, h,
            [{"name": bad_name, "description": "d",
              "source": {"source": "url", "url": "https://github.com/acme/dir-empty.git", "sha": "2" * 40}}],
            {},
        )

    ranked = get_directory(client, h, search=tok)
    assert directory_names(ranked) == [tok, f"{tok}-extra", bad_name, n_title, n_tag, n_desc]
    assert directory_entry(ranked, bad_name)["status"] == "unsupported"
    assert directory_entry(ranked, bad_name)["unsupported_reason"]
    assert directory_entry(ranked, bad_name)["install"] is None
    assert ranked["count"] == 6

    # Filters
    mcps = get_directory(client, h, kind="mcp")
    assert {e["kind"] for e in mcps["data"]} == {"mcp"} and tok in directory_names(mcps)
    plugins = get_directory(client, h, kind="plugin")
    assert directory_names(plugins) == [bad_name]
    sources = get_directory(client, h, source="core-marketplace")
    assert directory_names(sources) == [bad_name]
    assert directory_names(get_directory(client, h, source="core-catalog")) == []
    assert directory_names(get_directory(client, h, category=tok)) == [n_tag]
    assert directory_names(get_directory(client, h, search="no-such-" + tok)) == []

    page = get_directory(client, h, search=tok, skip=1, limit=2)
    assert directory_names(page) == [f"{tok}-extra", bad_name]
    assert page["count"] == 6, "count is the total, not the page size"
    assert get_directory(client, h, search=tok, skip=10)["data"] == []
    get_directory(client, h, limit=0, expected_status=422)
    get_directory(client, h, limit=5001, expected_status=422)
    get_directory(client, h, kind="nope", expected_status=422)


def test_runs_on_desktop_drops_a_skill_needing_a_cloud_only_credential(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """A catalog skill declaring an ssh_key slot is not desktop-runnable; an api_token one is."""
    h = superuser_token_headers
    dev = make_person(client, h)
    local_name, cloud_name = _slug("local-cred"), _slug("cloud-cred")
    for name, ctype in ((local_name, "api_token"), (cloud_name, "ssh_key")):
        agent_id, env_id = make_agent_with_env(client, dev.headers, f"src-{name}")
        write_skill_with_credentials(env_id, name, [{"slot": f"slot-{name}", "type": ctype}])
        publish_skill(client, dev.headers, agent_id, name, visibility="public")

    everything = directory_names(get_directory(client, dev.headers))
    assert local_name in everything and cloud_name in everything
    on_desktop = directory_names(get_directory(client, dev.headers, runs_on="desktop"))
    assert local_name in on_desktop
    assert cloud_name not in on_desktop
    get_directory(client, dev.headers, runs_on="cloud", expected_status=422)
    cloud = directory_entry(get_directory(client, dev.headers), cloud_name)
    assert [c["type"] for c in cloud["requires"]["credentials"]] == ["ssh_key"]


def test_etag_conditional_get_and_immediate_change_after_each_write(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. Repeat reads share an ETag; If-None-Match -> 304 with no body.
    2. An MCP create, an MCP import, a ban and a marketplace sync each change
       the ETag on the very next read (no waiting for the cache TTL).
    """
    h = superuser_token_headers
    first = _etag(client, h)
    assert _etag(client, h) == first

    r = client.get(DIRECTORY_URL, headers={**h, "If-None-Match": first})
    assert r.status_code == 304 and r.content == b""
    assert r.headers["ETag"] == first
    r = client.get(DIRECTORY_URL, headers={**h, "If-None-Match": '"other", ' + first})
    assert r.status_code == 304
    r = client.get(DIRECTORY_URL, headers={**h, "If-None-Match": '"stale"'})
    assert r.status_code == 200 and r.json()["etag"] == first

    # MCP create
    name = _slug("etag-mcp")
    entry = create_mcp_entry(client, h, mcp_http_body(name))
    after_create = _etag(client, h)
    assert after_create != first
    assert client.get(DIRECTORY_URL, headers={**h, "If-None-Match": first}).status_code == 200

    # MCP import
    import_mcp_index(client, h, {"version": 1, "servers": [opencinna_server(_slug("imp"))]})
    after_import = _etag(client, h)
    assert after_import != after_create

    # Ban hides, unban restores: the etag follows
    set_mcp_access(client, h, entry["id"], "banned", reason="nope")
    banned = _etag(client, h)
    assert banned != after_import
    assert name not in directory_names(get_directory(client, h))
    set_mcp_access(client, h, entry["id"], "default")
    assert name in directory_names(get_directory(client, h))

    # Marketplace sync adding a skill
    before_sync = _etag(client, h)
    new_skills_marketplace(client, h, skills_repo(("etag-skill",), broken=()))
    assert _etag(client, h) != before_sync
    assert "etag-skill" in directory_names(get_directory(client, h))


def test_marketplace_publisher_is_verified_only_for_the_owners_own_entries(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """Verified = entry author equals the marketplace owner; no author -> not verified, owner name."""
    h = superuser_token_headers
    own, foreign, anon = _slug("own"), _slug("foreign"), _slug("anon")
    entries = [
        _local_entry(own, author={"name": "Snap"}),
        _local_entry(foreign, author={"name": "Someone Else"}),
        _local_entry(anon),
    ]
    files = {f"plugins/{n}/commands/c.md": "#" for n in (own, foreign, anon)}
    market = create_marketplace(client, h, url=f"https://github.com/example/ver-{uuid.uuid4().hex[:8]}.git")
    sync_marketplace(client, h, market["id"],
                     populate=claude_repo(entries, {f"plugins/{n}/commands/c.md": "#" for n in (own, foreign, anon)}, name="ver"))
    assert files
    payload = get_directory(client, h)
    assert directory_entry(payload, own)["publisher"]["verified"] is True
    assert directory_entry(payload, foreign)["publisher"] == {"name": "Someone Else", "verified": False}
    anon_pub = directory_entry(payload, anon)["publisher"]
    assert anon_pub["verified"] is False and anon_pub["name"] == "Snap"


def test_marketplace_plugin_requires_credentials_with_source_and_oauth_app(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    Plan: docs/plans/plugin_credential_slots_plan.md §2 (T5).
      1. An OAuth app serves the Odoo host; a claude plugin declares the Odoo
         slot + an unmatched oauth2_app slot in .cinna-plugin/plugin.json, and
         its skill repeats the Odoo slot and adds an api_token slot
      2. The plugin row's requires.credentials is deduped (plugin description
         wins; a plugin entry without one takes the skill duplicate's), carries
         source, and resolves oauth_app only for the matched oauth2_app slot
      3. A catalog skill declaring the same Odoo slot keeps source/oauth_app null
      4. Disabling the app → ETag changes at once, oauth_app null; re-enabling
         and renaming → ETag changes, the new name is shown
    """
    import json

    from tests.utils.oauth_app import create_oauth_app, update_oauth_app

    h = superuser_token_headers
    tag = uuid.uuid4().hex[:8]
    odoo = f"https://do-{tag}.example.com"
    unmatched = f"https://nobody-{tag}.example.com"
    gh = f"github.com/acme-{tag}"
    app = create_oauth_app(client, h, api_base_url=odoo)

    # ── Phase 1: plugin + catalog skill ───────────────────────────────
    plug_name = _slug("cred-plug")
    manifest = {
        "schema": 1,
        "credentials": [
            {"slot": odoo, "type": "oauth2_app", "description": "From the plugin"},
            {"slot": unmatched, "type": "oauth2_app"},
            # No description here: the skill's duplicate supplies it.
            {"slot": gh, "type": "api_token"},
        ],
    }
    skill_md = (
        "---\nname: report\ndescription: Reports.\ncredentials:\n"
        f"  - slot: {odoo}\n    type: oauth2_app\n    description: From the skill\n"
        f"  - slot: {gh}\n    type: api_token\n    description: GitHub token\n"
        "---\n\n# report\n"
    )
    with stubbed_plugin_fetch({}):
        _plugin_market(
            client,
            h,
            [_local_entry(plug_name)],
            {
                f"plugins/{plug_name}/.cinna-plugin/plugin.json": json.dumps(manifest),
                f"plugins/{plug_name}/skills/report/SKILL.md": skill_md,
            },
        )
    dev = make_person(client, h)
    cat_name = _slug("cat-odoo")
    agent_id, env_id = make_agent_with_env(client, dev.headers, f"src-{cat_name}")
    write_skill_with_credentials(env_id, cat_name, [{"slot": odoo, "type": "oauth2_app"}])
    publish_skill(client, dev.headers, agent_id, cat_name, visibility="public")

    # ── Phase 2: marketplace row ──────────────────────────────────────
    payload = get_directory(client, h)
    plug = directory_entry(payload, plug_name)
    creds = plug["requires"]["credentials"]
    assert [(c["slot"], c["type"]) for c in creds] == [
        (odoo, "oauth2_app"),
        (unmatched, "oauth2_app"),
        (gh, "api_token"),
    ]
    assert creds[0] == {
        "slot": odoo,
        "type": "oauth2_app",
        "description": "From the plugin",
        "provided_by": "user",
        "publisher_credential_id": None,
        "producer_agent_id": None,
        "producer_agent_name": None,
        "source": "plugin",
        "oauth_app": {"id": app["id"], "name": app["name"]},
        "auth": None,
        "fields": None,
    }
    assert creds[1]["source"] == "plugin" and creds[1]["oauth_app"] is None
    # The kept (plugin) entry has no description: the later duplicate's wins.
    assert creds[2]["source"] == "plugin"
    assert creds[2]["description"] == "GitHub token"
    assert creds[2]["oauth_app"] is None

    # ── Phase 3: catalog row unchanged ────────────────────────────────
    cat = directory_entry(payload, cat_name)
    [cat_cred] = cat["requires"]["credentials"]
    assert cat_cred["slot"] == odoo
    assert cat_cred.get("source") is None and cat_cred.get("oauth_app") is None

    # ── Phase 4: app edits move the ETag and the resolved app ─────────
    before = _etag(client, h)
    update_oauth_app(client, h, app["id"], enabled=False)
    disabled_etag = _etag(client, h)
    assert disabled_etag != before
    plug = directory_entry(get_directory(client, h), plug_name)
    assert plug["requires"]["credentials"][0]["oauth_app"] is None

    renamed = f"Renamed OAuth app {tag}"
    update_oauth_app(client, h, app["id"], enabled=True, name=renamed)
    assert _etag(client, h) not in (before, disabled_etag)
    plug = directory_entry(get_directory(client, h), plug_name)
    assert plug["requires"]["credentials"][0]["oauth_app"] == {"id": app["id"], "name": renamed}


def test_marketplace_plugin_requires_credentials_serve_auth_and_fields(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    api-credential-fields V5: ``requires.credentials[].auth/fields`` come from
    ``.cinna-plugin/plugin.json`` only.
      1. A plugin declares a basic slot with fields, a query slot, a plain
         api_token slot; its skill repeats the basic slot without them
      2. The served rows carry the full ``auth`` shape and ``fields`` with
         defaults filled in; undeclared slots serve null
      3. A plugin with an invalid ``auth`` declares no credentials
    """
    import json

    h = superuser_token_headers
    tag = uuid.uuid4().hex[:8]
    basic, query, plain = f"b-{tag}.example.com", f"q-{tag}.example.com", f"p-{tag}.example.com"
    good, bad = _slug("fields-plug"), _slug("bad-plug")
    manifest = {
        "schema": 1,
        "credentials": [
            {
                "slot": basic,
                "type": "api_token",
                "auth": {"scheme": "basic", "username": "{param.email}"},
                "fields": [
                    {"key": "email", "label": "Email", "placeholder": "me@org.com"},
                    {"key": "acct", "secret": True, "required": False},
                    {"key": "region", "default": "eu", "description": "Region"},
                ],
            },
            {"slot": query, "type": "api_token", "auth": {"scheme": "query", "query_param": "api_key"}},
            {"slot": plain, "type": "api_token"},
        ],
    }
    bad_manifest = {
        "schema": 1,
        "credentials": [{"slot": plain, "type": "api_token", "auth": {"scheme": "basic"}}],
    }
    skill_md = (
        "---\nname: report\ndescription: Reports.\ncredentials:\n"
        f"  - slot: {basic}\n    type: api_token\n    description: Repeat\n"
        "---\n\n# report\n"
    )
    with stubbed_plugin_fetch({}):
        _plugin_market(
            client, h, [_local_entry(good), _local_entry(bad)],
            {
                f"plugins/{good}/.cinna-plugin/plugin.json": json.dumps(manifest),
                f"plugins/{good}/skills/report/SKILL.md": skill_md,
                f"plugins/{bad}/.cinna-plugin/plugin.json": json.dumps(bad_manifest),
                f"plugins/{bad}/commands/go.md": "# go\n",
            },
        )

    payload = get_directory(client, h)
    creds = {c["slot"]: c for c in directory_entry(payload, good)["requires"]["credentials"]}
    assert set(creds) == {basic, query, plain}

    assert creds[basic]["auth"] == {
        "scheme": "basic", "template": None,
        "username": "{param.email}", "query_param": None,
    }
    assert creds[basic]["fields"] == [
        {"key": "email", "label": "Email", "description": None, "required": True,
         "secret": False, "default": None, "placeholder": "me@org.com"},
        {"key": "acct", "label": None, "description": None, "required": False,
         "secret": True, "default": None, "placeholder": None},
        {"key": "region", "label": None, "description": "Region", "required": True,
         "secret": False, "default": "eu", "placeholder": None},
    ]
    assert creds[query]["auth"] == {
        "scheme": "query", "template": None, "username": None, "query_param": "api_key",
    }
    assert creds[query]["fields"] is None
    assert creds[plain]["auth"] is None and creds[plain]["fields"] is None

    bad_entry = directory_entry(payload, bad)
    assert bad_entry["requires"]["credentials"] == []


def test_reverse_domain_slot_resolves_the_app_holding_that_default(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    Plan: docs/plans/oauth_app_default_service_uri_plan.md §3 (D4, D7).
      1. A plugin declares an oauth2_app slot that is a reverse-domain id; an
         app holds it as its default Service URI → the row resolves that app
      2. Another plugin slot names a different reverse-domain id no app holds
         → oauth_app null
      3. The admin moves the default to the second id → on the very next read
         (ETag changed) the first slot no longer resolves, the second does
    """
    import json

    from tests.utils.oauth_app import create_oauth_app, update_oauth_app

    h = superuser_token_headers
    tag = uuid.uuid4().hex[:8]
    slot = f"com.example.do-{tag}"
    later = f"com.example.later-{tag}"
    # The api_base_url host is unrelated to either slot: only the exact tier matches.
    app = create_oauth_app(
        client, h, api_base_url=f"https://erp-{tag}.example.org", default_service_uri=slot
    )

    plug_name = _slug("rdns-plug")
    manifest = {
        "schema": 1,
        "credentials": [
            {"slot": slot, "type": "oauth2_app"},
            {"slot": later, "type": "oauth2_app"},
        ],
    }
    with stubbed_plugin_fetch({}):
        _plugin_market(
            client,
            h,
            [_local_entry(plug_name)],
            {
                f"plugins/{plug_name}/.cinna-plugin/plugin.json": json.dumps(manifest),
                f"plugins/{plug_name}/skills/report/SKILL.md": (
                    "---\nname: report\ndescription: Reports.\n---\n\n# report\n"
                ),
            },
        )

    # ── Phase 1–2: exact default resolves; an unheld id does not ──────
    creds = directory_entry(get_directory(client, h), plug_name)["requires"]["credentials"]
    assert [c["slot"] for c in creds] == [slot, later]
    assert creds[0]["oauth_app"] == {"id": app["id"], "name": app["name"]}
    assert creds[1]["oauth_app"] is None

    # ── Phase 3: moving the default moves the resolution at once ──────
    before = _etag(client, h)
    update_oauth_app(client, h, app["id"], default_service_uri=later)
    assert _etag(client, h) != before
    creds = directory_entry(get_directory(client, h), plug_name)["requires"]["credentials"]
    assert creds[0]["oauth_app"] is None
    assert creds[1]["oauth_app"] == {"id": app["id"], "name": app["name"]}


def test_marketplace_plugin_requires_repositories_and_mcp_are_served_exactly(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    Plan §2.2 worked example, §3.2, §2.3.
      1. A plugin declares a fixed write repository, a user-chosen one with an
         owner and an MCP server defined in .mcp.json; a second plugin has no
         Cinna manifest
      2. The plugin row serves both arrays exactly, in manifest order
      3. The no-manifest plugin, a catalog skill and an MCP-directory entry
         serve ``[]`` for both
    """
    import json

    h = superuser_token_headers
    dev = make_person(client, h)
    plug_name, plain_name = _slug("needs-plug"), _slug("needs-plain")
    manifest = {
        "schema": 1,
        "repositories": [
            {"role": "specs", "url": "https://github.com/acme/product-specs", "access": "write",
             "description": "Feature specs live here, one folder per feature"},
            {"role": "product", "url": None, "owner": "acme",
             "description": "The product's code repo. You choose it when you add the plugin"},
        ],
        "mcp": [{"server": "atlassian", "description": "Jira and Confluence: tickets, specs, comments"}],
    }
    mcp_json = {"mcpServers": {"atlassian": {"type": "http", "url": "https://mcp.example.com/v1/mcp"}}}
    with stubbed_plugin_fetch({}):
        _plugin_market(
            client,
            h,
            [_local_entry(plug_name), _local_entry(plain_name)],
            {
                f"plugins/{plug_name}/.cinna-plugin/plugin.json": json.dumps(manifest),
                f"plugins/{plug_name}/.mcp.json": json.dumps(mcp_json),
                f"plugins/{plain_name}/commands/go.md": "# go",
            },
        )
    cat_name = _slug("needs-cat")
    publish_skill_package(client, dev.headers, cat_name, visibility="public")
    mcp_name = _slug("needs-mcp")
    create_mcp_entry(client, h, mcp_http_body(mcp_name))

    payload = get_directory(client, h)
    plug = directory_entry(payload, plug_name)
    assert plug["requires"]["credentials"] == []
    assert plug["requires"]["repositories"] == [
        {"role": "specs", "url": "https://github.com/acme/product-specs", "owner": None,
         "access": "write", "description": "Feature specs live here, one folder per feature"},
        {"role": "product", "url": None, "owner": "acme", "access": "read",
         "description": "The product's code repo. You choose it when you add the plugin"},
    ]
    assert plug["requires"]["mcp"] == [
        {"server": "atlassian", "description": "Jira and Confluence: tickets, specs, comments",
         "transport": "http", "url": "https://mcp.example.com/v1/mcp", "auth": "none",
         "headers": False}
    ]
    assert plug["components"]["repositories"] == plug["requires"]["repositories"]
    assert plug["components"]["mcp"] == plug["requires"]["mcp"]

    for name in (plain_name, cat_name, mcp_name):
        row = directory_entry(payload, name)
        assert row is not None, name
        assert row["requires"]["repositories"] == [], name
        assert row["requires"]["mcp"] == [], name


def test_etag_moves_when_a_sync_adds_a_need_and_holds_when_nothing_changes(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. Sync a plugin without needs; read the ETag
    2. Re-sync the same tree: the ETag is unchanged and If-None-Match answers 304
    3. Re-sync with a new commit whose manifest adds a repository: the ETag
       changes and the row serves the need
    """
    import json

    h = superuser_token_headers
    name = _slug("etag-needs")
    market = create_marketplace(
        client, h, url=f"https://github.com/example/etag-{uuid.uuid4().hex[:8]}.git"
    )
    files = {f"plugins/{name}/commands/go.md": "# go"}

    def sync(files_, commit):
        with stubbed_plugin_fetch({}):
            sync_marketplace(
                client, h, market["id"],
                populate=claude_repo([_local_entry(name)], files_, name="etag-needs-market"),
                commit_hash=commit,
            )

    sync(files, "c0ffee000011")
    first = _etag(client, h)
    assert directory_entry(get_directory(client, h), name)["requires"]["repositories"] == []

    sync(files, "c0ffee000011")
    assert _etag(client, h) == first
    r = client.get(DIRECTORY_URL, headers={**h, "If-None-Match": first})
    assert r.status_code == 304 and r.content == b""

    with_need = {
        **files,
        f"plugins/{name}/.cinna-plugin/plugin.json": json.dumps(
            {"schema": 1, "repositories": [{"role": "specs", "url": "https://github.com/acme/specs"}]}
        ),
    }
    sync(with_need, "c0ffee000012")
    assert _etag(client, h) != first
    row = directory_entry(get_directory(client, h), name)
    assert [r["role"] for r in row["requires"]["repositories"]] == ["specs"]


def test_row_stored_before_plugin_requirements_keeps_its_credentials_and_installs_as_before(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """
    1. A plugin declares one api_token slot; a repository and an MCP need are
       dropped from its stored components (DB seam: pre-feature row)
    2. The directory serves its credentials unchanged and ``[]`` for both new
       arrays; the install provisions the same slot
    """
    import json

    h = superuser_token_headers
    tag = uuid.uuid4().hex[:8]
    slot = f"old-{tag}.example.com"
    name = _slug("pre-needs")
    manifest = {
        "schema": 1,
        "credentials": [{"slot": slot, "type": "api_token", "description": "Token"}],
        "repositories": [{"role": "specs", "url": "https://github.com/acme/specs"}],
    }
    market = create_marketplace(client, h, url=f"https://github.com/example/pre-{tag}.git")
    with stubbed_plugin_fetch({}):
        sync_marketplace(
            client, h, market["id"],
            populate=claude_repo(
                [_local_entry(name)],
                {
                    f"plugins/{name}/.cinna-plugin/plugin.json": json.dumps(manifest),
                    f"plugins/{name}/commands/go.md": "# go",
                },
                name="pre-needs-market",
            ),
        )
    plugin = plugins_by_name(discover_plugins(client, h, marketplace_id=market["id"]))[name]
    before = directory_entry(get_directory(client, h), name)["requires"]["credentials"]
    assert [c["slot"] for c in before] == [slot]

    make_components_pre_needs(db, plugin["id"])
    # The seam writes the row without bumping the directory version, so the
    # cached index still holds the old body; an MCP write invalidates it.
    create_mcp_entry(client, h, mcp_http_body(_slug("bust")))

    row = directory_entry(get_directory(client, h), name)
    assert row["requires"]["credentials"] == before
    assert row["requires"]["repositories"] == [] and row["requires"]["mcp"] == []

    _, dev_headers = make_developer(client, h)
    agent_id, _ = make_agent_with_env(client, dev_headers, f"Pre-{tag}")
    installed = install_agent_plugin(client, dev_headers, agent_id, plugin["id"])
    assert [(p["slot"], p["outcome"]) for p in installed["credential_provisioning"]] == [
        (slot, "placeholder_created")
    ]
