"""Helpers for marketplace plugins in API tests.

A marketplace plugin row is only ever created by a *sync* — there is no "add
plugin" endpoint — so seeding one means driving the real sync route with the
git clone stubbed out. That is the same seam
``tests/api/agents/core/agents_resilient_plugins_test.py`` uses; it lives here
so a second test file does not need a second copy of the ninety lines.

Two seams, deliberately different:

* ``seed_marketplace_plugin`` stubs the **parser** too and hands it a row —
  the fastest way to get one plugin a test only needs as a fixture.
* ``sync_marketplace(populate=...)`` stubs only the clone and writes a real
  fixture repository into it, so the parser under test, ``_upsert_plugins``
  and discover are all shipping code. Use this one whenever what the parser
  produces is part of the assertion.
"""
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings

API = settings.API_V1_STR
PLUGINS_BASE = f"{API}/llm-plugins"


def create_marketplace(
    client: TestClient,
    superuser_headers: dict[str, str],
    *,
    url: str = "https://example.com/plugins.git",
    public_discovery: bool = True,
    marketplace_type: str | None = None,
    access_mode: str | None = "allow_all",
    expected_status: int = 200,
    run_initial_sync: bool = False,
) -> dict:
    """Register a plugin marketplace. Superuser-only route.

    The route schedules the first sync as a FastAPI background task
    (``run_marketplace_sync``), which the TestClient runs right after the
    response — against the real git clone. By default that task is replaced by
    a no-op, so the marketplace stays as created and the test drives its own
    ``sync_marketplace(populate=...)``. Pass ``run_initial_sync=True`` only
    with the clone stubbed (``stubbed_clone``) around the call.

    ``marketplace_type`` is the repository format (``claude`` | ``codex`` |
    ``skills``). Omitted, the route's own default (``claude``) applies, so an
    unknown value can be passed deliberately to assert the 422.
    ``access_mode`` (``allow_all`` | ``allowlist``) is required by the route;
    pass ``None`` to omit it and assert the 422.
    """
    payload: dict = {
        "url": url,
        "git_branch": "main",
        "public_discovery": public_discovery,
    }
    if access_mode is not None:
        payload["access_mode"] = access_mode
    if marketplace_type is not None:
        payload["type"] = marketplace_type
    if run_initial_sync:
        r = client.post(
            f"{PLUGINS_BASE}/marketplaces", headers=superuser_headers, json=payload
        )
    else:
        with patch("app.api.routes.llm_plugins.run_marketplace_sync"):
            r = client.post(
                f"{PLUGINS_BASE}/marketplaces", headers=superuser_headers, json=payload
            )
    assert r.status_code == expected_status, (
        f"create marketplace: expected {expected_status}, got "
        f"{r.status_code}: {r.text}"
    )
    return r.json()


def update_marketplace(
    client: TestClient,
    superuser_headers: dict[str, str],
    marketplace_id: str,
    payload: dict,
    *,
    expected_status: int = 200,
) -> dict:
    """PUT ``/llm-plugins/marketplaces/{id}``."""
    r = client.put(
        f"{PLUGINS_BASE}/marketplaces/{marketplace_id}",
        headers=superuser_headers,
        json=payload,
    )
    assert r.status_code == expected_status, (
        f"update marketplace: expected {expected_status}, got "
        f"{r.status_code}: {r.text}"
    )
    return r.json()


def get_marketplace(
    client: TestClient,
    superuser_headers: dict[str, str],
    marketplace_id: str,
) -> dict:
    """GET ``/llm-plugins/marketplaces/{id}`` — status, message, metadata."""
    r = client.get(
        f"{PLUGINS_BASE}/marketplaces/{marketplace_id}", headers=superuser_headers
    )
    assert r.status_code == 200, r.text
    return r.json()


@contextmanager
def stubbed_clone(
    populate: Callable[[Path], None] | None = None,
    *,
    commit_hash: str = "abc123def456",
) -> Iterator[None]:
    """Replace the sync's git clone with a fixture repository on disk.

    ``populate`` receives the throwaway clone directory the real
    ``sync_marketplace`` created and writes the repository's files into it —
    a ``.agents/plugins/marketplace.json``, a tree of ``SKILL.md`` folders,
    whatever the format under test reads. **The parser itself is not stubbed**:
    everything from the catalog file down through ``_upsert_plugins`` to
    discover is the shipping code path.
    """

    def _fake_clone(url, target_dir, branch, ssh_key=None):
        if populate is not None:
            populate(Path(target_dir))

        class _FakeRepo:
            pass

        return _FakeRepo()

    with (
        patch(
            "app.services.plugins.llm_plugin_service.clone_repository",
            side_effect=_fake_clone,
        ),
        patch(
            "app.services.plugins.llm_plugin_service.get_current_commit_hash",
            return_value=commit_hash,
        ),
    ):
        yield


def sync_marketplace(
    client: TestClient,
    superuser_headers: dict[str, str],
    marketplace_id: str,
    *,
    populate: Callable[[Path], None] | None = None,
    commit_hash: str = "abc123def456",
    expected_status: int = 200,
) -> dict:
    """Sync ``marketplace_id`` against the fixture repo ``populate`` writes."""
    with stubbed_clone(populate, commit_hash=commit_hash):
        r = client.post(
            f"{PLUGINS_BASE}/marketplaces/{marketplace_id}/sync",
            headers=superuser_headers,
        )
    assert r.status_code == expected_status, (
        f"sync marketplace: expected {expected_status}, got "
        f"{r.status_code}: {r.text}"
    )
    return r.json()


def discover_plugins(
    client: TestClient,
    headers: dict[str, str],
    *,
    search: str | None = None,
    plugin_type: str | None = None,
    category: str | None = None,
    marketplace_id: str | None = None,
    limit: int | None = None,
) -> dict:
    """GET ``/llm-plugins/discover`` — the full ``{data, count}`` payload."""
    params: dict = {}
    if search is not None:
        params["search"] = search
    if plugin_type is not None:
        params["plugin_type"] = plugin_type
    if category is not None:
        params["category"] = category
    if marketplace_id is not None:
        params["marketplace_id"] = marketplace_id
    if limit is not None:
        params["limit"] = limit
    r = client.get(f"{PLUGINS_BASE}/discover", headers=headers, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def plugins_by_name(payload: dict) -> dict[str, dict]:
    """Discover rows keyed by plugin name."""
    rows = {row["name"]: row for row in payload["data"]}
    assert len(rows) == len(payload["data"]), (
        f"two rows share a name: {[r['name'] for r in payload['data']]}"
    )
    return rows


def list_agent_plugins(
    client: TestClient, headers: dict[str, str], agent_id: str
) -> list[dict]:
    """GET ``/llm-plugins/agents/{id}/plugins`` — the link rows."""
    r = client.get(f"{PLUGINS_BASE}/agents/{agent_id}/plugins", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["data"]


def upgrade_agent_plugin(
    client: TestClient,
    headers: dict[str, str],
    agent_id: str,
    link_id: str,
    *,
    expected_status: int = 200,
) -> dict:
    """POST ``/llm-plugins/agents/{id}/plugins/{link_id}/upgrade``."""
    r = client.post(
        f"{PLUGINS_BASE}/agents/{agent_id}/plugins/{link_id}/upgrade",
        headers=headers,
    )
    assert r.status_code == expected_status, (
        f"upgrade plugin: expected {expected_status}, got {r.status_code}: {r.text}"
    )
    return r.json()


def force_marketplace_type(db: Session, marketplace_id: str, raw_type: str) -> None:
    """Write ``type`` straight onto the row, bypassing the API's validation.

    A documented DB seam, and a narrow one: the create/update schemas validate
    ``type`` against ``MarketplaceType``, which is *the behaviour under test* —
    so the "legacy row written before that validation existed" this exercises
    cannot be produced through any endpoint. Only the model is imported (never
    a service or CRUD function), and only this one column is written.
    """
    from app.models.plugins.llm_plugin import LLMPluginMarketplace

    marketplace = db.get(LLMPluginMarketplace, uuid.UUID(str(marketplace_id)))
    assert marketplace is not None, f"marketplace {marketplace_id} not found"
    marketplace.type = raw_type
    db.add(marketplace)
    db.commit()


def orphan_plugin_link(db: Session, link_id: str) -> None:
    """Null one install's ``plugin_id``, keeping its snapshot names.

    A documented DB seam, and a narrow one: this is the state a link is left in
    by an *older* build — orphaned while its marketplace entry was gone, then
    left behind when the entry came back. The sync now re-attaches such a link
    the moment the entry reappears (``_reattach_orphaned_links``), which is
    exactly the behaviour under test, so the state cannot be produced through
    any endpoint any more. Only the model is imported, and only this one column
    is written.
    """
    from app.models.plugins.llm_plugin import AgentPluginLink

    link = db.get(AgentPluginLink, uuid.UUID(str(link_id)))
    assert link is not None, f"plugin link {link_id} not found"
    assert link.snapshot_plugin_name, (
        "the snapshot names are the identity this seam depends on"
    )
    link.plugin_id = None
    db.add(link)
    db.commit()


def clear_link_repository_url(db: Session, link_id: str) -> None:
    """Null one install's ``snapshot_repository_url``, keeping everything else.

    A documented DB seam, and a narrow one: this is the state of a marketplace
    install made *before* the column existed and already orphaned *before*
    migration ``d7b41e0c9a35`` ran — the migration backfills from the live
    marketplace row only where ``plugin_id`` survived, so an already-orphaned
    link had nothing to backfill from and keeps a NULL. Every install written
    since records the URL (``llm_plugin_service.py:1716``), so this state is
    unreachable through any endpoint, and it is exactly the fleet the
    fail-closed rule in ``_reattach_orphaned_links`` is about. Only the model is
    imported, and only this one column is written.
    """
    from app.models.plugins.llm_plugin import AgentPluginLink

    link = db.get(AgentPluginLink, uuid.UUID(str(link_id)))
    assert link is not None, f"plugin link {link_id} not found"
    link.snapshot_repository_url = None
    db.add(link)
    db.commit()


def force_plugin_type(db: Session, plugin_id: str, raw_type: str) -> None:
    """Write ``plugin_type`` straight onto a marketplace plugin row.

    A documented DB seam. ``plugin_type`` is copied from ``marketplace.type``
    on every sync, and that column is now a closed ``Literal`` — so a row
    holding a word from before that vocabulary existed (the documented values
    once included ``custom``) is unreachable through the API. That legacy row
    is what the manifest builder's allowlist exists for. Only the model is
    imported, and only this one column is written.
    """
    from app.models.plugins.llm_plugin import LLMPluginMarketplacePlugin

    plugin = db.get(LLMPluginMarketplacePlugin, uuid.UUID(str(plugin_id)))
    assert plugin is not None, f"plugin {plugin_id} not found"
    plugin.plugin_type = raw_type
    db.add(plugin)
    db.commit()


@contextmanager
def capturing_plugin_manifest(lifecycle_manager) -> Iterator[list[dict]]:
    """Route every environment adapter at one stub and collect its manifests.

    ``build_plugin_manifest`` has no endpoint of its own — the manifest is only
    ever observable as the argument the environment adapter is handed during an
    install/sync. Yields the list the adapter appends to, newest last.
    """
    from tests.stubs.environment_adapter_stub import EnvironmentTestAdapter

    captured: list[dict] = []

    class _Capture(EnvironmentTestAdapter):
        async def set_plugins(self, manifest: dict) -> list[dict]:
            captured.append(manifest)
            return await super().set_plugins(manifest)

    original = lifecycle_manager.get_adapter
    lifecycle_manager.get_adapter = lambda env: _Capture()
    try:
        yield captured
    finally:
        lifecycle_manager.get_adapter = original


def seed_marketplace_plugin(
    client: TestClient,
    superuser_headers: dict[str, str],
    marketplace_id: str,
    *,
    name: str = "test-plugin",
    marketplace_name: str = "test-marketplace",
    description: str = "Test plugin",
    source_path: str | None = None,
    commit_hash: str = "abc123def456",
    version: str = "1.0",
    author_name: str | None = "tester",
    author_email: str | None = "tester@example.com",
    homepage: str = "",
    owner_name: str | None = None,
) -> dict:
    """Sync one plugin row into ``marketplace_id`` and return its discover row.

    The clone and the parser are stubbed; everything downstream of them — the
    upsert, the marketplace metadata, discover — is the real code path.

    ``owner_name`` lands on the *marketplace* (its ``metadata``), which is
    what a manifest with a blank ``author`` falls back to for its author label.
    """
    from app.models.plugins.llm_plugin import PluginSourceType

    source_path = source_path or f"plugins/{name}"
    metadata: dict = {"name": marketplace_name}
    if owner_name is not None:
        metadata["owner_name"] = owner_name
    parsed = {
        "metadata": metadata,
        "plugins": [
            {
                "name": name,
                "description": description,
                "version": version,
                "author_name": author_name,
                "author_email": author_email,
                "category": "tools",
                "homepage": homepage,
                "source_path": source_path,
                "source_type": PluginSourceType.local,
                "source_url": None,
                "source_branch": "main",
                "config": {"name": name},
            }
        ],
    }

    def _fake_clone(url, target_dir, branch, ssh_key=None):
        class _FakeRepo:
            pass

        return _FakeRepo()

    with (
        patch(
            "app.services.plugins.llm_plugin_service.clone_repository",
            side_effect=_fake_clone,
        ),
        patch(
            "app.services.plugins.llm_plugin_service.get_current_commit_hash",
            return_value=commit_hash,
        ),
        patch(
            "app.services.plugins.llm_plugin_service."
            "LLMPluginService._parse_claude_marketplace",
            return_value=parsed,
        ),
    ):
        r = client.post(
            f"{PLUGINS_BASE}/marketplaces/{marketplace_id}/sync",
            headers=superuser_headers,
        )
        assert r.status_code == 200, r.text

    r = client.get(
        f"{PLUGINS_BASE}/discover", headers=superuser_headers, params={"search": name}
    )
    assert r.status_code == 200, r.text
    matched = [p for p in r.json()["data"] if p["name"] == name]
    assert matched, f"plugin {name!r} not found after sync"
    return matched[0]


def install_agent_plugin(
    client: TestClient,
    headers: dict[str, str],
    agent_id: str,
    plugin_id: str,
    *,
    conversation_mode: bool = True,
    building_mode: bool = True,
    expected_status: int = 200,
) -> dict:
    """POST ``/llm-plugins/agents/{agent_id}/plugins``."""
    r = client.post(
        f"{PLUGINS_BASE}/agents/{agent_id}/plugins",
        headers=headers,
        json={
            "plugin_id": plugin_id,
            "conversation_mode": conversation_mode,
            "building_mode": building_mode,
        },
    )
    assert r.status_code == expected_status, (
        f"install plugin: expected {expected_status}, got {r.status_code}: {r.text}"
    )
    return r.json()


def delete_marketplace(
    client: TestClient,
    superuser_headers: dict[str, str],
    marketplace_id: str,
    *,
    expected_status: int = 200,
) -> dict:
    """DELETE ``/llm-plugins/marketplaces/{id}`` — takes its plugin rows with it."""
    r = client.delete(
        f"{PLUGINS_BASE}/marketplaces/{marketplace_id}", headers=superuser_headers
    )
    assert r.status_code == expected_status, (
        f"delete marketplace: expected {expected_status}, got "
        f"{r.status_code}: {r.text}"
    )
    return r.json()


# ── Plugin snapshots (claude / codex marketplaces) ───────────────────────────


def _write_tree(dest: Path, files: dict) -> None:
    for rel, content in files.items():
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")


def claude_repo(
    entries: list[dict],
    files: dict | None = None,
    name: str | None = None,
) -> Callable[[Path], None]:
    """``populate`` for a claude marketplace: a catalog listing ``entries``
    (raw marketplace.json plugin dicts) plus ``files`` (path -> text/bytes) for
    local plugin trees."""
    import json

    def populate(root: Path) -> None:
        _write_tree(
            root,
            {
                ".claude-plugin/marketplace.json": json.dumps(
                    {"name": name or f"snap-{uuid.uuid4().hex[:8]}", "owner": {"name": "Snap"}, "plugins": entries}
                ),
                **(files or {}),
            },
        )

    return populate


class PluginFetchStub:
    """What ``stubbed_plugin_fetch`` yields: call records and fault switches."""

    def __init__(self, trees_by_url: dict, commits_by_url: dict | None) -> None:
        self.trees_by_url = trees_by_url
        self.commits_by_url = commits_by_url or {}
        self.fetch_calls: list[dict] = []
        self.ls_remote_calls: list[tuple] = []
        #: urls whose fetch / ls-remote raises a transient git error
        self.fail_urls: set[str] = set()
        #: called with the url in the middle of every fetch (race simulation)
        self.on_fetch: Callable[[str], None] | None = None

    def commit_for(self, url: str) -> str:
        return self.commits_by_url.get(url, "f" * 40)

    def fetch_urls(self) -> list[str]:
        return [c["url"] for c in self.fetch_calls]


@contextmanager
def stubbed_plugin_fetch(
    trees_by_url: dict[str, dict | Callable[[Path], None]],
    *,
    commits_by_url: dict[str, str] | None = None,
) -> Iterator[PluginFetchStub]:
    """Replace the worker's two network seams with in-memory repositories.

    ``trees_by_url`` maps a canonical https url to ``{relative path: text |
    bytes}`` (or a ``populate(dest)`` callable). The worker calls
    ``git_operations.fetch_tree`` / ``ls_remote_commit`` by module attribute,
    so patching them there is enough. Without this a sync with external
    entries would try a real network fetch.
    """
    from app.services.knowledge.git_operations import GitOperationError

    stub = PluginFetchStub(trees_by_url, commits_by_url)

    def _tree(url: str):
        if url in trees_by_url:
            return trees_by_url[url]
        return trees_by_url.get(url.removesuffix(".git"))

    def _fetch(url, dest, *, sha=None, ref=None, subdirs=None):
        stub.fetch_calls.append(
            {"url": url, "sha": sha, "ref": ref, "subdirs": subdirs}
        )
        if stub.on_fetch is not None:
            stub.on_fetch(url)
        if url in stub.fail_urls:
            raise GitOperationError(f"fetch of {url} failed (stub)")
        tree = _tree(url)
        if tree is None:
            raise GitOperationError(f"no stub tree for {url}")
        if callable(tree):
            tree(Path(dest))
        else:
            _write_tree(Path(dest), tree)
        return sha or stub.commit_for(url)

    def _ls_remote(url, ref=None):
        stub.ls_remote_calls.append((url, ref))
        if url in stub.fail_urls:
            raise GitOperationError(f"ls-remote of {url} failed (stub)")
        return stub.commit_for(url)

    with (
        patch("app.services.knowledge.git_operations.fetch_tree", side_effect=_fetch),
        patch(
            "app.services.knowledge.git_operations.ls_remote_commit",
            side_effect=_ls_remote,
        ),
    ):
        yield stub


def _plugin_row(db: Session, plugin_id: str):
    from app.models.plugins.llm_plugin import LLMPluginMarketplacePlugin

    row = db.get(LLMPluginMarketplacePlugin, uuid.UUID(str(plugin_id)))
    assert row is not None, f"plugin {plugin_id} not found"
    return row


def hold_snapshot_lease(db: Session, plugin_id: str, *, seconds: int = 3600) -> None:
    """Make a pending row look claimed by a live worker (lease in the future).

    A documented DB seam: a lease held by *another process* has no endpoint.
    Only the three claim columns are written.
    """
    from datetime import UTC, datetime, timedelta

    row = _plugin_row(db, plugin_id)
    row.snapshot_claim_id = uuid.uuid4()
    row.snapshot_lease_until = datetime.now(UTC).replace(tzinfo=None) + timedelta(
        seconds=seconds
    )
    db.add(row)
    db.commit()


def make_components_pre_feature(db: Session, plugin_id: str) -> None:
    """Drop the credential keys from a row's ``components``, as a pre-feature sync wrote it.

    A documented DB seam: rows analysed before credential slots existed have
    no ``credentials`` / ``has_cinna_manifest`` / ``warnings`` keys, and no
    endpoint can produce such a row any more.
    """
    row = _plugin_row(db, plugin_id)
    components = dict(row.components or {})
    for key in ("credentials", "has_cinna_manifest", "warnings"):
        components.pop(key, None)
    row.components = components
    db.add(row)
    db.commit()


def make_components_pre_needs(db: Session, plugin_id: str) -> None:
    """Drop only the ``repositories`` and ``mcp`` keys from a row's ``components``.

    A documented DB seam: rows analysed before plugin requirements existed
    carry credentials, ``has_cinna_manifest`` and ``warnings`` but not the two
    new arrays, and no endpoint can produce such a row any more. Everything
    else in ``components`` is left as the sync wrote it.
    """
    row = _plugin_row(db, plugin_id)
    components = dict(row.components or {})
    for key in ("repositories", "mcp"):
        components.pop(key, None)
    row.components = components
    db.add(row)
    db.commit()


def make_components_pre_manifest_version(db: Session, plugin_id: str) -> None:
    """Make a claude row look analysed before the plugin manifest's version was read.

    A documented DB seam: such rows have no ``manifest_version`` key in
    ``components`` (and an empty ``version`` when the entry names none), and no
    endpoint can produce one any more.
    """
    db.expire_all()
    row = _plugin_row(db, plugin_id)
    components = dict(row.components or {})
    components.pop("manifest_version")
    row.components = components
    row.version = (row.config or {}).get("version") or ""
    db.add(row)
    db.commit()


def make_link_pre_feature(db: Session, link_id: str) -> None:
    """Null one install's frozen ``snapshot_credential_specs``, as a pre-feature install left it.

    A documented DB seam, and a narrow one: links installed before credential
    slots existed carry no frozen specs, and every install written since
    freezes them, so the state is unreachable through any endpoint. Only the
    model is imported, and only this one column is written.
    """
    from app.models.plugins.llm_plugin import AgentPluginLink

    link = db.get(AgentPluginLink, uuid.UUID(str(link_id)))
    assert link is not None, f"plugin link {link_id} not found"
    link.snapshot_credential_specs = None
    db.add(link)
    db.commit()


def make_link_pre_needs(db: Session, link_id: str) -> None:
    """Null one install's frozen ``snapshot_needs``, as an install from before needs left it.

    A documented DB seam, and a narrow one: every install and update written
    since freezes the needs, so the state is unreachable through any endpoint.
    Only the model is imported, and only this one column is written.
    """
    from app.models.plugins.llm_plugin import AgentPluginLink

    link = db.get(AgentPluginLink, uuid.UUID(str(link_id)))
    assert link is not None, f"plugin link {link_id} not found"
    link.snapshot_needs = None
    db.add(link)
    db.commit()


def expire_snapshot_lease(db: Session, plugin_id: str) -> None:
    """Move a row's lease into the past (a worker that died / a backoff elapsed)."""
    from datetime import UTC, datetime, timedelta

    row = _plugin_row(db, plugin_id)
    row.snapshot_lease_until = datetime.now(UTC).replace(tzinfo=None) - timedelta(
        seconds=5
    )
    db.add(row)
    db.commit()


def snapshot_lease_seconds_left(db: Session, plugin_id: str) -> float | None:
    """Seconds until the row's lease lapses (None: no lease). Read-only seam."""
    from datetime import UTC, datetime

    db.expire_all()
    row = _plugin_row(db, plugin_id)
    if row.snapshot_lease_until is None:
        return None
    return (
        row.snapshot_lease_until - datetime.now(UTC).replace(tzinfo=None)
    ).total_seconds()


def list_marketplace_entries(
    client: TestClient,
    headers: dict[str, str],
    marketplace_id: str,
    *,
    expected_status: int = 200,
    **params,
) -> dict:
    """GET ``/llm-plugins/marketplaces/{id}/entries`` (snapshot_status, search, skip, limit)."""
    r = client.get(
        f"{PLUGINS_BASE}/marketplaces/{marketplace_id}/entries",
        headers=headers,
        params=params,
    )
    assert r.status_code == expected_status, r.text
    return r.json()


def entries_by_name(payload: dict) -> dict[str, dict]:
    return {row["name"]: row for row in payload["data"]}


def retry_snapshots(
    client: TestClient,
    headers: dict[str, str],
    marketplace_id: str,
    *,
    include_all: bool = False,
    expected_status: int = 200,
) -> dict:
    """POST ``/llm-plugins/marketplaces/{id}/snapshots/retry[?all=true]``."""
    r = client.post(
        f"{PLUGINS_BASE}/marketplaces/{marketplace_id}/snapshots/retry",
        headers=headers,
        params={"all": "true"} if include_all else {},
    )
    assert r.status_code == expected_status, r.text
    return r.json()


def get_plugin_archive(
    client: TestClient,
    headers: dict[str, str],
    plugin_id: str,
    *,
    sha256: str | None = None,
):
    """GET ``/llm-plugins/plugins/{id}/archive`` — the raw response."""
    return client.get(
        f"{PLUGINS_BASE}/plugins/{plugin_id}/archive",
        headers=headers,
        params={"sha256": sha256} if sha256 is not None else {},
    )


# ── Plugin credential slots and the env archive (credential-slots plan §3) ───


def cinna_plugin_files(
    name: str,
    credentials: list[dict] | None = None,
    *,
    skill_credentials: dict[str, list[dict]] | None = None,
) -> dict[str, str]:
    """Files of a local claude plugin under ``plugins/<name>/``.

    ``credentials`` go into ``.cinna-plugin/plugin.json`` (``schema: 1``);
    ``skill_credentials`` maps a skill name to the ``credentials:`` block of
    its ``SKILL.md``. A command is always present so the entry has components.
    """
    import json

    files: dict[str, str] = {f"plugins/{name}/commands/go.md": "# go\n"}
    if credentials is not None:
        files[f"plugins/{name}/.cinna-plugin/plugin.json"] = json.dumps(
            {"schema": 1, "credentials": credentials}
        )
    for skill, creds in (skill_credentials or {}).items():
        front = f"name: {skill}\ndescription: Does {skill} things.\n"
        if creds:
            front += "credentials:\n"
            for c in creds:
                front += f"  - slot: {c['slot']}\n    type: {c['type']}\n"
                if c.get("description"):
                    front += f"    description: {c['description']}\n"
        files[f"plugins/{name}/skills/{skill}/SKILL.md"] = f"---\n{front}---\n\n# {skill}\n"
    return files


def get_plugin_install_preview(
    client: TestClient,
    headers: dict[str, str],
    agent_id: str,
    plugin_id: str,
    *,
    expected_status: int = 200,
) -> dict:
    """GET ``/llm-plugins/agents/{agent_id}/plugins/install-preview?plugin_id=``."""
    r = client.get(
        f"{PLUGINS_BASE}/agents/{agent_id}/plugins/install-preview",
        headers=headers,
        params={"plugin_id": plugin_id},
    )
    assert r.status_code == expected_status, (
        f"install preview: expected {expected_status}, got {r.status_code}: {r.text}"
    )
    return r.json()


def get_env_plugin_archive(
    client: TestClient,
    headers: dict[str, str],
    plugin_id: str,
    sha256: str | None,
):
    """GET ``/llm-plugins/env/plugins/{id}/archive`` — the raw response."""
    return client.get(
        f"{PLUGINS_BASE}/env/plugins/{plugin_id}/archive",
        headers=headers,
        params={"sha256": sha256} if sha256 is not None else {},
    )


def age_marketplace_status(
    db: Session,
    marketplace_id: str,
    *,
    status: str,
    sync_started_ago_minutes: float | None = None,
    created_ago_minutes: float | None = None,
    clear_sync_markers: bool = False,
) -> None:
    """Put a marketplace row into a status it was left in *minutes ago*.

    A documented DB seam, and a narrow one: ``repair_stale_status`` acts on
    rows a killed server left behind (``syncing`` for longer than 15 minutes,
    ``pending`` and never synced for longer than 2). Real time cannot pass in a
    test and no endpoint writes a back-dated ``sync_started_at`` /
    ``created_at``, so the state is unreachable through the API. Only the model
    is imported; only status, ``sync_started_at``, ``created_at`` and (with
    ``clear_sync_markers``) ``last_sync_at`` / ``sync_started_at`` are written.
    """
    from datetime import UTC, datetime, timedelta

    from app.models.plugins.llm_plugin import LLMPluginMarketplace

    marketplace = db.get(LLMPluginMarketplace, uuid.UUID(str(marketplace_id)))
    assert marketplace is not None, f"marketplace {marketplace_id} not found"
    now = datetime.now(UTC)
    marketplace.status = status
    if clear_sync_markers:
        marketplace.last_sync_at = None
        marketplace.sync_started_at = None
    if sync_started_ago_minutes is not None:
        marketplace.sync_started_at = now - timedelta(minutes=sync_started_ago_minutes)
    if created_ago_minutes is not None:
        marketplace.created_at = now - timedelta(minutes=created_ago_minutes)
    db.add(marketplace)
    db.commit()
