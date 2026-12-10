"""Cloud install of a marketplace plugin provisions its credential slots (T6).

Plan: docs/plans/plugin_credential_slots_plan.md §3. A plugin's declared slots
(``.cinna-plugin/plugin.json`` + its skills' ``credentials:``) are frozen on the
link at install and provisioned under the skill install policy: a credential
the installer owns on the slot is reused, else a placeholder is created (an
``oauth2_app`` placeholder is bound to the OAuth app only when exactly one
enabled app matches). Nothing blocks the install. Uninstall releases only the
placeholders no other link still declares; upgrade provisions added slots and
releases dropped ones. Git is stubbed (``sync_marketplace(populate=...)``).

Scenarios:
  1. Preview → install → Addons ``credential_issues`` → uninstall, with one
     reused credential, two oauth2_app placeholders (one/two app matches) and a
     slot a catalog skill on the same agent also declares.
  2. Upgrade to a version that drops one slot and adds another.

Sync-side declarations are covered in
``tests/api/agents/marketplace_skills/marketplace_plugin_credentials_test.py``;
the match rule in ``tests/unit/test_oauth_app_match.py``.
"""
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from tests.utils.addons import addons_by_name, get_agent_addons
from tests.utils.credential import (
    create_random_credential,
    get_agent_credentials,
    get_credential,
    unlink_credential_from_agent,
    update_credential,
)
from tests.utils.llm_plugin import (
    PLUGINS_BASE,
    cinna_plugin_files,
    claude_repo,
    create_marketplace,
    discover_plugins,
    get_plugin_install_preview,
    install_agent_plugin,
    list_agent_plugins,
    make_link_pre_feature,
    plugins_by_name,
    seed_marketplace_plugin,
    stubbed_plugin_fetch,
    sync_marketplace,
    upgrade_agent_plugin,
)
from tests.utils.oauth_app import create_oauth_app
from tests.utils.skill_catalog import (
    install_skill,
    make_agent_with_env,
    make_developer,
    patched_skill_storage,
    publish_skill,
    uninstall_agent_plugin,
    write_skill_with_credentials,
)


API = settings.API_V1_STR


@pytest.fixture(autouse=True)
def skill_storage(tmp_path: Path):
    with patched_skill_storage(tmp_path / "skill-storage") as root:
        yield root


def _entry(name: str) -> dict:
    return {"name": name, "description": f"{name} plugin", "source": f"./plugins/{name}"}


def _sync_plugin(client, su, market_id, name, files, commit) -> dict:
    with stubbed_plugin_fetch({}):
        synced = sync_marketplace(
            client, su, market_id,
            populate=claude_repo([_entry(name)], files, name="slots-market"),
            commit_hash=commit,
        )
    assert synced["status"] == "connected", synced
    return plugins_by_name(discover_plugins(client, su, marketplace_id=market_id))[name]


def _by_slot(items: list[dict]) -> dict[str, dict]:
    return {item["slot"]: item for item in items}


def _agent_slots(client, headers, agent_id) -> dict[str, dict]:
    return {
        c["service_uri"]: c
        for c in get_agent_credentials(client, headers, agent_id)["data"]
        if c.get("service_uri")
    }


def test_install_provisions_slots_and_uninstall_releases_only_placeholders(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. Three OAuth apps: one serves ONE, two serve TWO. The installer owns an
       api_token credential on TOK. The plugin declares ONE, TWO (oauth2_app)
       and TOK in its manifest; its skill declares KEEP (api_token).
    2. Install preview: TOK linked_existing (the owned credential), the rest
       placeholder_created; source and oauth_app per slot.
    3. Install: the same outcomes; ONE's placeholder is bound to its app, TWO's
       (ambiguous) is not; all are linked to the agent.
    4. Addons: the plugin row lists ONE/TWO/KEEP as not_configured with the
       placeholder id and the app; TOK is satisfied.
    5. A catalog skill declaring KEEP is installed on the same agent and reuses
       KEEP's placeholder.
    6. Uninstall the plugin: ONE/TWO placeholders deleted, the owned TOK
       credential stays (still linked), KEEP's placeholder stays linked.
    """
    su = superuser_token_headers
    tag = uuid.uuid4().hex[:8]
    one, two = f"https://one-{tag}.example.com", f"https://two-{tag}.example.com"
    tok, keep = f"tok-{tag}.example.com", f"keep-{tag}.example.com"
    plugin_name = f"slots-{tag}"

    # ── Phase 1: apps, an owned credential, the plugin ────────────────
    app_one = create_oauth_app(client, su, api_base_url=one)
    two_apps = [create_oauth_app(client, su, match_uris=[two]) for _ in range(2)]
    top_two = min(two_apps, key=lambda a: a["name"])

    dev, headers = make_developer(client, su)
    agent_id, _ = make_agent_with_env(client, headers, f"Slots-{tag}")
    owned = create_random_credential(client, headers, credential_type="api_token")
    update_credential(client, headers, owned["id"], service_uri=tok)

    market = create_marketplace(client, su, url=f"https://github.com/example/slots-{tag}.git")
    files = cinna_plugin_files(
        plugin_name,
        [
            {"slot": one, "type": "oauth2_app", "description": "ERP one"},
            {"slot": two, "type": "oauth2_app"},
            {"slot": tok, "type": "api_token", "description": "Token"},
        ],
        skill_credentials={"helper": [{"slot": keep, "type": "api_token"}]},
    )
    plugin = _sync_plugin(client, su, market["id"], plugin_name, files, "c0ffee000001")

    # ── Phase 2: preview ──────────────────────────────────────────────
    preview = get_plugin_install_preview(client, headers, agent_id, plugin["id"])
    assert preview["plugin_id"] == plugin["id"]
    pv = _by_slot(preview["credentials"])
    assert list(pv) == [one, two, tok, keep]
    assert pv[one]["outcome"] == "placeholder_created" and pv[one]["needs_setup"] is True
    assert pv[one]["source"] == "plugin" and pv[one]["description"] == "ERP one"
    assert pv[one]["oauth_app"] == {"id": app_one["id"], "name": app_one["name"]}
    assert pv[two]["outcome"] == "placeholder_created"
    assert pv[two]["oauth_app"] == {"id": top_two["id"], "name": top_two["name"]}
    assert pv[tok]["outcome"] == "linked_existing"
    assert pv[tok]["credential_id"] == owned["id"] and pv[tok]["oauth_app"] is None
    assert pv[keep]["outcome"] == "placeholder_created"
    assert pv[keep]["source"] == "skill:helper" and pv[keep]["oauth_app"] is None
    for item in pv.values():
        assert item["provided_by"] == "user" and item["type"] in ("oauth2_app", "api_token")
    # Read-only: nothing was linked.
    assert set(_agent_slots(client, headers, agent_id)) & {one, two, tok, keep} == set()

    # Access guards: another user's agent, an unknown plugin.
    _, stranger = make_developer(client, su)
    get_plugin_install_preview(client, stranger, agent_id, plugin["id"], expected_status=404)
    r = client.get(
        f"{PLUGINS_BASE}/agents/{agent_id}/plugins/install-preview",
        headers=headers, params={"plugin_id": str(uuid.uuid4())},
    )
    assert r.status_code == 404, r.text

    # ── Phase 3: install ──────────────────────────────────────────────
    installed = install_agent_plugin(client, headers, agent_id, plugin["id"])
    prov = _by_slot(installed["credential_provisioning"])
    assert {s: p["outcome"] for s, p in prov.items()} == {
        one: "placeholder_created",
        two: "placeholder_created",
        tok: "linked_existing",
        keep: "placeholder_created",
    }
    assert prov[one]["oauth_app"] == {"id": app_one["id"], "name": app_one["name"]}
    assert prov[tok]["credential_id"] == owned["id"]
    ph = {slot: prov[slot]["credential_id"] for slot in (one, two, keep)}
    assert all(ph.values()) and len(set(ph.values())) == 3

    ph_one = get_credential(client, headers, ph[one])
    assert ph_one["is_placeholder"] is True and ph_one["service_uri"] == one
    assert ph_one["type"] == "oauth2_app"
    assert ph_one["oauth_app_id"] == app_one["id"]
    ph_two = get_credential(client, headers, ph[two])
    assert ph_two["is_placeholder"] is True and ph_two["oauth_app_id"] is None
    linked = _agent_slots(client, headers, agent_id)
    assert {linked[s]["id"] for s in (one, two, keep)} == set(ph.values())
    assert linked[tok]["id"] == owned["id"]

    # ── Phase 4: Addons credential_issues on the marketplace row ──────
    row = addons_by_name(get_agent_addons(client, headers, agent_id))[plugin_name]
    assert row["status"] == "warning"
    assert row["status_code"] == "credential_missing"
    assert sorted(row["credential_issues"], key=lambda i: i["slot"]) == sorted(
        [
            {"slot": one, "type": "oauth2_app", "reason": "not_configured",
             "credential_id": ph[one],
             "oauth_app": {"id": app_one["id"], "name": app_one["name"]}},
            {"slot": two, "type": "oauth2_app", "reason": "not_configured",
             "credential_id": ph[two],
             "oauth_app": {"id": top_two["id"], "name": top_two["name"]}},
            {"slot": keep, "type": "api_token", "reason": "not_configured",
             "credential_id": ph[keep], "oauth_app": None},
        ],
        key=lambda i: i["slot"],
    )

    # ── Phase 5: a catalog skill also declares KEEP ───────────────────
    _, pub_headers = make_developer(client, su)
    pub_agent, pub_env = make_agent_with_env(client, pub_headers, f"Keep-Pub-{tag}")
    skill_name = f"keeper-{tag}"
    write_skill_with_credentials(pub_env, skill_name, [{"slot": keep, "type": "api_token"}])
    revision = publish_skill(client, pub_headers, pub_agent, skill_name, visibility="public")
    cat = install_skill(client, headers, agent_id, revision["package_id"])
    assert cat["credential_provisioning"][0]["credential_id"] == ph[keep]

    # ── Phase 6: uninstall the plugin ─────────────────────────────────
    link_id = next(
        p["id"] for p in client.get(
            f"{PLUGINS_BASE}/agents/{agent_id}/plugins", headers=headers
        ).json()["data"] if p["plugin_id"] == plugin["id"]
    )
    uninstall_agent_plugin(client, headers, agent_id, link_id)

    for slot in (one, two):
        r = client.get(f"{PLUGINS_BASE.rsplit('/llm-plugins', 1)[0]}/credentials/{ph[slot]}",
                       headers=headers)
        assert r.status_code == 404, (slot, r.text)
    assert get_credential(client, headers, owned["id"])["is_placeholder"] is False
    linked = _agent_slots(client, headers, agent_id)
    assert one not in linked and two not in linked
    assert linked[tok]["id"] == owned["id"]
    assert linked[keep]["id"] == ph[keep]
    assert get_credential(client, headers, ph[keep])["is_placeholder"] is True


def test_upgrade_provisions_added_slots_and_releases_dropped_ones(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. v1 declares A and B; install → two placeholders
    2. A re-sync ships v2 declaring B and C
    3. Upgrade → A's placeholder released (deleted), B's untouched, C's created
       and linked; the Addons row lists B and C
    """
    su = superuser_token_headers
    tag = uuid.uuid4().hex[:8]
    a, b, c = (f"{x}-{tag}.example.com" for x in ("aa", "bb", "cc"))
    plugin_name = f"upg-{tag}"
    dev, headers = make_developer(client, su)
    agent_id, _ = make_agent_with_env(client, headers, f"Upg-{tag}")
    market = create_marketplace(client, su, url=f"https://github.com/example/upg-{tag}.git")

    # ── Phase 1: v1 install ───────────────────────────────────────────
    v1 = cinna_plugin_files(
        plugin_name, [{"slot": a, "type": "api_token"}, {"slot": b, "type": "api_token"}]
    )
    plugin = _sync_plugin(client, su, market["id"], plugin_name, v1, "c0ffee000001")
    installed = install_agent_plugin(client, headers, agent_id, plugin["id"])
    ph = {p["slot"]: p["credential_id"] for p in installed["credential_provisioning"]}
    assert set(ph) == {a, b}

    # ── Phase 2: v2 is synced ─────────────────────────────────────────
    v2 = cinna_plugin_files(
        plugin_name, [{"slot": b, "type": "api_token"}, {"slot": c, "type": "api_token"}]
    )
    _sync_plugin(client, su, market["id"], plugin_name, v2, "c0ffee000002")
    # The link still holds v1's slots until the upgrade.
    assert {a, b} <= set(_agent_slots(client, headers, agent_id))

    # ── Phase 3: upgrade ──────────────────────────────────────────────
    link_id = next(
        p["id"] for p in client.get(
            f"{PLUGINS_BASE}/agents/{agent_id}/plugins", headers=headers
        ).json()["data"] if p["plugin_id"] == plugin["id"]
    )
    upgrade_agent_plugin(client, headers, agent_id, link_id)

    linked = _agent_slots(client, headers, agent_id)
    assert a not in linked
    assert linked[b]["id"] == ph[b]
    assert c in linked and linked[c]["is_placeholder"] is True
    r = client.get(f"{PLUGINS_BASE.rsplit('/llm-plugins', 1)[0]}/credentials/{ph[a]}",
                   headers=headers)
    assert r.status_code == 404, r.text

    row = addons_by_name(get_agent_addons(client, headers, agent_id))[plugin_name]
    assert sorted(i["slot"] for i in row["credential_issues"]) == sorted([b, c])


def _link_of(client, headers, agent_id, plugin_id) -> dict:
    return next(
        p for p in list_agent_plugins(client, headers, agent_id)
        if p["plugin_id"] == plugin_id
    )


def test_same_commit_with_a_changed_archive_is_an_update(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. v1 installed on commit X; no update
    2. The entry is re-synced on the same commit X with changed files (new
       archive, new slot) -> has_update is true
    3. Upgrade provisions the new slot and has_update turns false
    """
    su = superuser_token_headers
    tag = uuid.uuid4().hex[:8]
    a, b = f"aa-{tag}.example.com", f"bb-{tag}.example.com"
    plugin_name = f"arch-{tag}"
    dev, headers = make_developer(client, su)
    agent_id, _ = make_agent_with_env(client, headers, f"Arch-{tag}")
    market = create_marketplace(client, su, url=f"https://github.com/example/arch-{tag}.git")

    v1 = cinna_plugin_files(plugin_name, [{"slot": a, "type": "api_token"}])
    plugin = _sync_plugin(client, su, market["id"], plugin_name, v1, "c0ffee000001")
    install_agent_plugin(client, headers, agent_id, plugin["id"])
    link = _link_of(client, headers, agent_id, plugin["id"])
    assert link["has_update"] is False

    v2 = cinna_plugin_files(
        plugin_name, [{"slot": a, "type": "api_token"}, {"slot": b, "type": "api_token"}]
    )
    v2[f"plugins/{plugin_name}/commands/extra.md"] = "# extra\n"
    _sync_plugin(client, su, market["id"], plugin_name, v2, "c0ffee000001")
    link = _link_of(client, headers, agent_id, plugin["id"])
    assert link["has_update"] is True

    upgrade_agent_plugin(client, headers, agent_id, link["id"])

    assert b in _agent_slots(client, headers, agent_id)
    assert _link_of(client, headers, agent_id, plugin["id"])["has_update"] is False


def test_pre_feature_link_is_an_update_and_upgrade_provisions_its_slots(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """
    1. A plugin declaring a slot is installed; its link is then rewritten to the
       pre-feature shape (no frozen specs; DB seam) and the slot is unlinked
    2. Same commit, same archive, yet has_update is true (specs differ)
    3. Upgrade provisions the slot again (credential_issues list it) and
       has_update turns false
    """
    su = superuser_token_headers
    tag = uuid.uuid4().hex[:8]
    a = f"pre-{tag}.example.com"
    plugin_name = f"pref-{tag}"
    dev, headers = make_developer(client, su)
    agent_id, _ = make_agent_with_env(client, headers, f"Pref-{tag}")
    market = create_marketplace(client, su, url=f"https://github.com/example/pref-{tag}.git")
    files = cinna_plugin_files(plugin_name, [{"slot": a, "type": "api_token"}])
    plugin = _sync_plugin(client, su, market["id"], plugin_name, files, "c0ffee000001")
    install_agent_plugin(client, headers, agent_id, plugin["id"])
    link = _link_of(client, headers, agent_id, plugin["id"])
    assert link["has_update"] is False
    placeholder_id = _agent_slots(client, headers, agent_id)[a]["id"]

    make_link_pre_feature(db, link["id"])
    unlink_credential_from_agent(client, headers, agent_id, placeholder_id)
    assert a not in _agent_slots(client, headers, agent_id)
    assert _link_of(client, headers, agent_id, plugin["id"])["has_update"] is True

    upgrade_agent_plugin(client, headers, agent_id, link["id"])

    assert a in _agent_slots(client, headers, agent_id)
    row = addons_by_name(get_agent_addons(client, headers, agent_id))[plugin_name]
    assert [i["slot"] for i in row["credential_issues"]] == [a]
    assert _link_of(client, headers, agent_id, plugin["id"])["has_update"] is False


def test_plugin_without_an_archive_on_the_same_commit_has_no_update(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    su = superuser_token_headers
    tag = uuid.uuid4().hex[:8]
    dev, headers = make_developer(client, su)
    agent_id, _ = make_agent_with_env(client, headers, f"NoArch-{tag}")
    market = create_marketplace(client, su, url=f"https://github.com/example/noarch-{tag}.git")
    plugin = seed_marketplace_plugin(client, su, market["id"], name=f"noarch-{tag}")
    install_agent_plugin(client, headers, agent_id, plugin["id"])

    link = _link_of(client, headers, agent_id, plugin["id"])

    assert link["has_update"] is False


def test_api_token_slot_auth_and_fields_prefill_the_placeholder_and_gate_completeness(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    api-credential-fields V5: a plugin's ``auth``/``fields`` for an api_token slot.
      1. The manifest declares a basic slot with two fields (one required with
         a default-less input, one optional with a default) and a plain slot;
         its skill repeats the first slot without any auth (nested keys are
         not read from SKILL.md)
      2. Install: the placeholder is prefilled (type, username, params,
         declared_fields) and the plain slot's placeholder stays empty
      3. The addons row reports both as not_configured
      4. Filling the token alone keeps the credential incomplete (required
         declared field empty); the issue stays; filling the field completes it
         and clears the issue; declared_fields survives the edits
      5. An owned credential on the slot is linked as-is, never rewritten (Q1)
    """
    su = superuser_token_headers
    tag = uuid.uuid4().hex[:8]
    rich, plain, owned_slot = (
        f"rich-{tag}.example.com", f"plain-{tag}.example.com", f"owned-{tag}.example.com",
    )
    plugin_name = f"fields-{tag}"
    dev, headers = make_developer(client, su)
    agent_id, _ = make_agent_with_env(client, headers, f"Fields-{tag}")
    owned = create_random_credential(client, headers, credential_type="api_token")
    update_credential(client, headers, owned["id"], service_uri=owned_slot)

    # ── Phase 1: the plugin ───────────────────────────────────────────
    auth = {"scheme": "basic", "username": "{param.email}"}
    fields = [
        {"key": "email", "label": "Account email", "placeholder": "me@org.com",
         "description": "Login"},
        {"key": "region", "required": False, "default": "eu"},
        {"key": "acct", "secret": True, "required": False},
    ]
    files = cinna_plugin_files(
        plugin_name,
        [
            {"slot": rich, "type": "api_token", "auth": auth, "fields": fields},
            {"slot": plain, "type": "api_token"},
            {"slot": owned_slot, "type": "api_token",
             "auth": {"scheme": "query", "query_param": "k"}},
        ],
        skill_credentials={"helper": [{"slot": rich, "type": "api_token"}]},
    )
    market = create_marketplace(client, su, url=f"https://github.com/example/fields-{tag}.git")
    plugin = _sync_plugin(client, su, market["id"], plugin_name, files, "c0ffee000009")
    # components are stored undeduped (plugin first, then the skill's repeat)
    served = {}
    for item in plugin["components"]["credentials"]:
        served.setdefault(item["slot"], item)
    assert served[rich]["auth"]["scheme"] == "basic"
    assert [f["key"] for f in served[rich]["fields"]] == ["email", "region", "acct"]
    assert served[plain]["auth"] is None and served[plain]["fields"] is None

    # ── Phase 2: install → prefilled placeholder ──────────────────────
    installed = install_agent_plugin(client, headers, agent_id, plugin["id"])
    prov = _by_slot(installed["credential_provisioning"])
    assert prov[rich]["outcome"] == "placeholder_created"
    assert prov[owned_slot]["outcome"] == "linked_existing"
    cid, plain_id = prov[rich]["credential_id"], prov[plain]["credential_id"]

    cred = get_credential(client, headers, cid)
    assert cred["is_placeholder"] is True and cred["status"] == "incomplete"
    data = client.get(f"{API}/credentials/{cid}/with-data", headers=headers).json()["credential_data"]
    assert data["api_token_type"] == "basic"
    assert data["basic_username"] == "{param.email}"
    assert data["params"] == [
        {"key": "email", "value": "", "secret": False},
        {"key": "region", "value": "eu", "secret": False},
        {"key": "acct", "value": "", "secret": True},
    ]
    assert data["declared_fields"] == [
        {"key": "email", "label": "Account email", "required": True, "secret": False,
         "description": "Login", "placeholder": "me@org.com"},
        {"key": "region", "label": "region", "required": False, "secret": False},
        {"key": "acct", "label": "acct", "required": False, "secret": True},
    ]
    plain_data = client.get(
        f"{API}/credentials/{plain_id}/with-data", headers=headers
    ).json()["credential_data"]
    assert "declared_fields" not in plain_data and "params" not in plain_data

    # Q1: the pre-existing owned credential was not rewritten.
    kept = client.get(f"{API}/credentials/{owned['id']}/with-data", headers=headers).json()
    assert "declared_fields" not in kept["credential_data"]
    assert kept["credential_data"]["api_token"] == "sk-test-token-789"

    # ── Phase 3: addons ───────────────────────────────────────────────
    def _issues() -> dict[str, str]:
        row = addons_by_name(get_agent_addons(client, headers, agent_id))[plugin_name]
        return {i["slot"]: i["reason"] for i in row["credential_issues"]}

    assert _issues() == {rich: "not_configured", plain: "not_configured"}

    # ── Phase 4: token alone is not enough; the required field completes ─
    r = client.put(
        f"{API}/credentials/{cid}", headers=headers,
        json={"credential_data": {**data, "api_token": "real-token"}},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "incomplete"
    r = client.put(
        f"{API}/credentials/{cid}", headers=headers,
        json={"credential_data": {
            **data, "api_token": "real-token",
            "params": [
                {"key": "email", "value": "me@org.com", "secret": False},
                {"key": "region", "value": "eu", "secret": False},
                {"key": "acct", "value": "", "secret": True},
            ],
        }},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "complete"
    assert _issues() == {plain: "not_configured"}
    after = client.get(f"{API}/credentials/{cid}/with-data", headers=headers).json()
    assert after["is_placeholder"] is False
    assert [f["key"] for f in after["credential_data"]["declared_fields"]] == [
        "email", "region", "acct"]

    # A client cannot downgrade a declared secret param to non-secret.
    r = client.put(
        f"{API}/credentials/{cid}", headers=headers,
        json={"credential_data": {
            **after["credential_data"],
            "params": [
                {"key": "email", "value": "me@org.com", "secret": False},
                {"key": "region", "value": "eu", "secret": False},
                {"key": "acct", "value": "s3cr3t-value-123", "secret": False},
            ],
        }},
    )
    assert r.status_code == 200, r.text
    stored = client.get(f"{API}/credentials/{cid}/with-data", headers=headers).json()
    secret_by_key = {p["key"]: p["secret"] for p in stored["credential_data"]["params"]}
    assert secret_by_key == {"email": False, "region": False, "acct": True}


def test_reverse_domain_slot_binds_the_app_holding_that_default(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    Plan: docs/plans/oauth_app_default_service_uri_plan.md §3 (D4).
      1. One app holds ``com.example.do-<tag>`` as its default Service URI;
         its endpoints are on an unrelated host
      2. A plugin declares that reverse-domain id as an oauth2_app slot
      3. Install → the placeholder is bound to the app and keeps the slot
         verbatim as its service_uri; the preview and provisioning name the app
    """
    su = superuser_token_headers
    tag = uuid.uuid4().hex[:8]
    slot = f"com.example.do-{tag}"
    plugin_name = f"rdns-{tag}"
    app = create_oauth_app(
        client, su, api_base_url=f"https://erp-{tag}.example.org", default_service_uri=slot
    )
    assert app["default_service_uri"] == slot

    _, headers = make_developer(client, su)
    agent_id, _ = make_agent_with_env(client, headers, f"Rdns-{tag}")
    market = create_marketplace(client, su, url=f"https://github.com/example/rdns-{tag}.git")
    files = cinna_plugin_files(plugin_name, [{"slot": slot, "type": "oauth2_app"}])
    plugin = _sync_plugin(client, su, market["id"], plugin_name, files, "c0ffee00d001")

    preview = _by_slot(get_plugin_install_preview(client, headers, agent_id, plugin["id"])["credentials"])
    assert preview[slot]["oauth_app"] == {"id": app["id"], "name": app["name"]}

    installed = install_agent_plugin(client, headers, agent_id, plugin["id"])
    prov = _by_slot(installed["credential_provisioning"])[slot]
    assert prov["outcome"] == "placeholder_created"
    assert prov["oauth_app"] == {"id": app["id"], "name": app["name"]}
    placeholder = get_credential(client, headers, prov["credential_id"])
    assert placeholder["type"] == "oauth2_app" and placeholder["is_placeholder"] is True
    assert placeholder["oauth_app_id"] == app["id"]
    assert placeholder["service_uri"] == slot
    assert _agent_slots(client, headers, agent_id)[slot]["id"] == prov["credential_id"]
