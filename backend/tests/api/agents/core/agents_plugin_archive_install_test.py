"""A private marketplace plugin installs from the backend's archive (T7, P8).

Plan: docs/plans/plugin_credential_slots_plan.md §3. A marketplace link pins
the entry's sync-time archive (``installed_archive_sha256``). The env manifest
entry carries ``archive: {url, sha256, ref, description}`` pointing at
``GET /llm-plugins/env/plugins/{id}/archive?sha256=``, which only the env token
of an agent holding a link pinning exactly that digest may read. ``git`` stays
on the entry (old images, fallback). Git is stubbed; the env token is minted by
the documented seam ``tests/utils/agent_env.create_env_with_token``. The
container half is unit-tested in
``tests/unit/test_marketplace_archive_container_install.py``.

Scenario:
  1. SSH-key marketplace with two plugins; install one → manifest has archive
     (env URL + pinned sha) and git
  2. Env route: 200 + digest headers for the linked env; 403 for another
     agent's env and for an unpinned sha; 422 without sha; 401 with a user JWT
  3. A re-sync with new content moves the entry's digest; the pinned one is
     still served
  4. The pinned file is gone → 404 snapshot_missing, and the next manifest
     carries archive null with git
"""
import hashlib
import uuid

from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from tests.utils.agent import create_agent_via_api
from tests.utils.agent_env import create_env_with_token
from tests.utils.background_tasks import drain_tasks
from tests.utils.llm_plugin import (
    capturing_plugin_manifest,
    cinna_plugin_files,
    claude_repo,
    create_marketplace,
    entries_by_name,
    get_env_plugin_archive,
    install_agent_plugin,
    list_marketplace_entries,
    stubbed_plugin_fetch,
    sync_marketplace,
    update_marketplace,
)
from tests.utils.marketplace_skills import archive_file
from tests.utils.ssh_key import generate_random_ssh_key

API = settings.API_V1_STR


def _entry(name: str) -> dict:
    return {"name": name, "description": f"{name} plugin", "source": f"./plugins/{name}"}


def _sync(client, su, mid, files, commit) -> dict[str, dict]:
    with stubbed_plugin_fetch({}):
        synced = sync_marketplace(
            client, su, mid,
            populate=claude_repo([_entry("odoo"), _entry("other")], files, name="private-mkt"),
            commit_hash=commit,
        )
    assert synced["status"] == "connected", synced
    return entries_by_name(list_marketplace_entries(client, su, mid, limit=50))


def test_private_marketplace_plugin_installs_from_the_pinned_archive(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    patch_environment_adapter,
) -> None:
    su = superuser_token_headers
    me = client.get(f"{API}/users/me", headers=su).json()

    # ── Phase 1: private marketplace, install, manifest ───────────────
    key = generate_random_ssh_key(client, su)
    market = create_marketplace(
        client, su, url=f"git@github.com:acme/private-{uuid.uuid4().hex[:8]}.git"
    )
    update_marketplace(client, su, market["id"], {"ssh_key_id": key["id"]})
    files = {**cinna_plugin_files("odoo"), **cinna_plugin_files("other")}
    rows = _sync(client, su, market["id"], files, "c0ffee000001")
    odoo, other = rows["odoo"], rows["other"]
    sha1 = odoo["archive_sha256"]
    assert odoo["snapshot_status"] == "ready" and sha1

    agent = create_agent_via_api(client, su, name="ArchiveInstall")
    drain_tasks()
    with capturing_plugin_manifest(patch_environment_adapter) as captured:
        install_agent_plugin(client, su, agent["id"], odoo["id"])
    assert captured, "set_plugins was not called — no running environment?"
    entry = next(e for e in captured[-1]["plugins"] if e["plugin_name"] == "odoo")
    base = settings.AGENT_ENV_BACKEND_URL.rstrip("/")
    assert entry["archive"] == {
        "url": f"{base}/api/v1/llm-plugins/env/plugins/{odoo['id']}/archive?sha256={sha1}",
        "sha256": sha1,
        "ref": sha1,
        "description": "odoo plugin",
    }
    assert entry["git"] and entry["git"]["url"]

    # ── Phase 2: the env route ────────────────────────────────────────
    _, env_headers = create_env_with_token(db, agent["id"], me["id"])
    r = get_env_plugin_archive(client, env_headers, odoo["id"], sha1)
    assert r.status_code == 200, r.text
    assert hashlib.sha256(r.content).hexdigest() == sha1
    assert r.headers["X-Archive-Sha256"] == sha1
    assert r.headers["X-Content-SHA256"] == sha1

    stranger = create_agent_via_api(client, su, name="ArchiveStranger")
    drain_tasks()
    _, stranger_headers = create_env_with_token(db, stranger["id"], me["id"])
    assert get_env_plugin_archive(client, stranger_headers, odoo["id"], sha1).status_code == 403
    # The plugin this agent did not install, and a digest the link does not pin.
    assert get_env_plugin_archive(client, env_headers, other["id"], other["archive_sha256"]).status_code == 403
    assert get_env_plugin_archive(client, env_headers, odoo["id"], "a" * 64).status_code == 403
    assert get_env_plugin_archive(client, env_headers, odoo["id"], None).status_code == 422
    assert get_env_plugin_archive(client, env_headers, odoo["id"], "XYZ").status_code == 422
    # A user JWT is not an env token.
    assert get_env_plugin_archive(client, su, odoo["id"], sha1).status_code == 401

    # ── Phase 3: new upstream content; the pinned digest survives ─────
    files_v2 = {**files, "plugins/odoo/commands/more.md": "# more\n"}
    rows = _sync(client, su, market["id"], files_v2, "c0ffee000002")
    sha2 = rows["odoo"]["archive_sha256"]
    assert sha2 and sha2 != sha1
    r = get_env_plugin_archive(client, env_headers, odoo["id"], sha1)
    assert r.status_code == 200, r.text
    assert hashlib.sha256(r.content).hexdigest() == sha1
    assert archive_file(market["id"], odoo["id"], sha1).is_file()
    # The link still pins sha1, so sha2 is not this env's to fetch.
    assert get_env_plugin_archive(client, env_headers, odoo["id"], sha2).status_code == 403

    # ── Phase 4: pinned file gone → 404, manifest falls back to git ───
    archive_file(market["id"], odoo["id"], sha1).unlink()
    r = get_env_plugin_archive(client, env_headers, odoo["id"], sha1)
    assert r.status_code == 404, r.text
    assert "snapshot_missing" in r.text
    with capturing_plugin_manifest(patch_environment_adapter) as captured:
        install_agent_plugin(client, su, agent["id"], other["id"])
    assert captured
    entries = {e["plugin_name"]: e for e in captured[-1]["plugins"]}
    assert entries["odoo"]["archive"] is None
    assert entries["odoo"]["git"] and entries["odoo"]["git"]["url"]
    assert entries["other"]["archive"]["sha256"] == rows["other"]["archive_sha256"]
