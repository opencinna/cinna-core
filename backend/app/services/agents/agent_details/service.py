"""AgentDetailsService: the three data paths behind ``GET .../details``.

- **Catalog cloud version** (``revision.snapshot_path`` set): the revision row
  plus the snapshot tree on disk.
- **Catalog desktop version** (no snapshot): the revision row plus the full
  ``cinna-agent.json`` and ``docs/`` blobs at ``git_commit_sha`` in the
  core-hosted repo.
- **Live agent**: DB rows only, plus the env cache columns
  (:mod:`.cache`). Never starts an environment. An installed bundle takes its
  custom file and credential slots from the installed revision.

A missing snapshot, repo or commit degrades to the revision-row facts with no
custom file; it never errors. Everything here is sync (routes run it in the
threadpool) except :meth:`AgentDetailsService.refresh_for_agent`, the owner's
explicit fresh read of a running environment.
"""

from __future__ import annotations

import hashlib
import json
import logging
import stat
import uuid
from pathlib import Path
from typing import Any

from sqlmodel import Session, col, select

from app.models.agents.agent import Agent
from app.models.agents.agent_details import AgentDetailsGenerated, AgentDetailsPublic
from app.models.agents.agent_handover import AgentHandoverConfig
from app.models.agents.agent_webhook import AgentWebhook
from app.models.bundles.agent_bundle import AgentBundle
from app.models.bundles.agent_bundle_revision import (
    CATALOG_REVISION_ORIGINS,
    AgentBundleRevision,
)
from app.models.environments.environment import AgentEnvironment
from app.models.plugins.llm_plugin import (
    AgentPluginLink,
    LLMPluginMarketplace,
    LLMPluginMarketplacePlugin,
    PluginSource,
)
from app.models.users.user import User
from app.services.agents.agent_details.cadence import describe_cron
from app.services.agents.agent_details.custom_file import (
    ABSENT,
    DETAILS_HTML_PATH,
    DETAILS_MD_PATH,
    MAX_DETAILS_BYTES,
    NO_CUSTOM,
    CustomResolution,
    FileProbe,
    resolve_custom,
    serve_content,
)
from app.services.agents.agent_details.generator import (
    DetailsFacts,
    Offers,
    render_markdown,
)
from app.services.agents.cli_commands_service import (
    CLI_COMMANDS_FILE_PATH,
    CLICommandsParseError,
    CLICommandsService,
)
from app.services.agents.cli_commands_service import (
    MAX_RAW_BYTES as MAX_CLI_COMMANDS_BYTES,
)
from app.services.bundles.credential_spec import listing_credential_specs
from app.services.catalog.catalog_access_service import BUNDLE, NOT_FOUND_DETAIL
from app.services.catalog.exceptions import CatalogNotFoundError

logger = logging.getLogger(__name__)

AGENT_NOT_FOUND_DETAIL = "Agent not found"
MANIFEST_PATH = "cinna-agent.json"
DEFAULT_ENTRYPOINT_PATH = "docs/ENTRYPOINT_PROMPT.md"
MAX_DESKTOP_MANIFEST_BYTES = 256 * 1024
MAX_ENTRYPOINT_BYTES = 64 * 1024
#: Skill sources that are the agent's own skills (plugin skills show as plugins).
_OWN_SKILL_SOURCES = {"local", "catalog"}

_REJECTION_REASONS = {
    "too_large": "is larger than 1 MiB",
    "invalid_encoding": "is not valid UTF-8 text",
}


class AgentDetailsNotFoundError(Exception):
    """The caller may not read this agent's Details, or it does not exist."""


def cache_headers(etag: str) -> dict[str, str]:
    """``ETag`` and ``Cache-Control`` for a Details answer (and its 304)."""
    return {"ETag": etag, "Cache-Control": "private, no-cache"}


def etag_matches(if_none_match: str | None, etag: str) -> bool:
    """RFC 9110 ``If-None-Match`` weak comparison against the current ``etag``.

    ``*`` matches any representation; a ``W/`` prefix is ignored on both sides;
    a comma-separated list (optional whitespace) matches when any tag does.
    """
    if not if_none_match:
        return False
    if if_none_match.strip() == "*":
        return True
    current = etag.strip().removeprefix("W/")
    for candidate in if_none_match.split(","):
        if candidate.strip().removeprefix("W/") == current:
            return True
    return False


# ── small readers ──────────────────────────────────────────────────


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _decode(probe: FileProbe) -> str | None:
    if not probe.exists or probe.data is None:
        return None
    try:
        return probe.data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _snapshot_workspace(revision: AgentBundleRevision) -> Path | None:
    """The workspace root inside a revision snapshot (v2 ``workspace/`` or
    the v1 flat layout), or ``None`` when the snapshot is gone."""
    from app.services.environments.workspace_classification import snapshot_layout

    if not revision.snapshot_path:
        return None
    root = Path(revision.snapshot_path)
    try:
        if not root.is_dir():
            return None
    except OSError:
        return None
    return root / "workspace" if snapshot_layout(root) == "v2_workspace" else root


def _probe_snapshot_file(
    workspace: Path | None, rel_path: str, max_bytes: int
) -> FileProbe:
    """``lstat`` the parent folder and the file (regular, no symlinks), then
    read at most ``max_bytes + 1`` bytes."""
    if workspace is None:
        return ABSENT
    path = workspace / rel_path
    try:
        parent = path.parent.lstat()
        if not stat.S_ISDIR(parent.st_mode):
            return ABSENT
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return ABSENT
        if info.st_size > max_bytes:
            return FileProbe(exists=True, size=info.st_size)
        with path.open("rb") as handle:
            data = handle.read(max_bytes + 1)
    except OSError:
        return ABSENT
    return FileProbe(exists=True, size=info.st_size, data=data)


def _read_blob(
    repo_id: uuid.UUID | None, sha: str | None, path: str, max_bytes: int
) -> FileProbe:
    from app.services.library.git_repo_storage import (
        GitRepoStorage,
        GitRepoStorageError,
    )

    if repo_id is None or not sha:
        return ABSENT
    try:
        return GitRepoStorage.read_blob_at(repo_id, sha, path, max_bytes)
    except GitRepoStorageError as exc:
        logger.warning(
            "agent_details: git read %s@%s:%s failed: %s", repo_id, sha, path, exc
        )
        return ABSENT


def _commands_from_text(raw: str | None) -> list[tuple[str, str | None]]:
    if not raw:
        return []
    try:
        return [
            (c.name, c.description) for c in CLICommandsService.parse_commands_file(raw)
        ]
    except CLICommandsParseError:
        return []


def _credentials(specs: object) -> list[tuple[str, str | None, str | None, str | None]]:
    return [
        (
            s["name"],
            _text(s.get("type")),
            _text(s.get("description")),
            _text(s.get("provided_by")),
        )
        for s in listing_credential_specs(specs)
        if _text(s.get("name"))
    ]


def _skills_summary(summary: object) -> tuple[list[tuple[str, str | None]], list[str]]:
    """``(skills, dashboard skill names)`` from a ``skills_summary`` list."""
    skills: list[tuple[str, str | None]] = []
    dashboards: list[str] = []
    for entry in summary if isinstance(summary, list) else []:
        if not isinstance(entry, dict) or not _text(entry.get("name")):
            continue
        skills.append((entry["name"], _text(entry.get("description"))))
        if entry.get("has_dashboards"):
            dashboards.append(entry["name"])
    return skills, dashboards


def _strings(values: object) -> list[str]:
    return [v for v in values if _text(v)] if isinstance(values, list) else []


def _named(entries: object, key: str = "name") -> list[dict]:
    return (
        [e for e in entries if isinstance(e, dict) and _text(e.get(key))]
        if isinstance(entries, list)
        else []
    )


def _plugin_row(
    session: Session, marketplace_name: str | None, plugin_name: str | None
) -> LLMPluginMarketplacePlugin | None:
    """The current marketplace plugin row a snapshot names, if it still exists."""
    if not marketplace_name or not plugin_name:
        return None
    return session.exec(
        select(LLMPluginMarketplacePlugin)
        .join(
            LLMPluginMarketplace,
            LLMPluginMarketplace.id == LLMPluginMarketplacePlugin.marketplace_id,
        )
        .where(
            LLMPluginMarketplace.name == marketplace_name,
            LLMPluginMarketplacePlugin.name == plugin_name,
        )
    ).first()


def _mcp_names(row: LLMPluginMarketplacePlugin | None) -> list[str]:
    components = (
        row.components if row is not None and isinstance(row.components, dict) else {}
    )
    return [s["name"] for s in _named(components.get("mcp_servers"))]


def _etag(body: dict[str, Any]) -> str:
    canonical = json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return '"sha256-' + hashlib.sha256(canonical.encode("utf-8")).hexdigest() + '"'


def _answer(
    facts: DetailsFacts, custom: CustomResolution, revision_number: int | None
) -> AgentDetailsPublic:
    generated = render_markdown(facts)
    content = serve_content(custom)
    body: dict[str, Any] = {
        "source": "custom" if content is not None else "generated",
        "format": custom.format if content is not None else "markdown",
        "content": content if content is not None else generated,
        "generated": {"format": "markdown", "content": generated},
        "warnings": list(custom.warnings),
        "revision_number": revision_number,
    }
    return AgentDetailsPublic(
        **{**body, "generated": AgentDetailsGenerated(**body["generated"])},
        etag=_etag(body),
    )


class AgentDetailsService:
    """Builds :class:`AgentDetailsPublic` for a catalog version or an agent."""

    # ── Catalog ────────────────────────────────────────────────────

    @staticmethod
    def for_catalog_item(
        session: Session, user: User, item_uuid: uuid.UUID, revision_number: int | None
    ) -> AgentDetailsPublic:
        """Details of one agent version (default: the latest). Raises
        ``CatalogNotFoundError`` (the ``get_catalog_item`` 404 body) for no
        access, an unknown item, a skill, a bundle without versions and an
        unknown or non-catalog ``revision_number``."""
        from app.services.catalog.catalog_item_service import CatalogItemService

        spec, bundle, _access = CatalogItemService.visible_item(
            session, user, item_uuid
        )
        if spec is not BUNDLE:
            raise CatalogNotFoundError(NOT_FOUND_DETAIL)
        revision = AgentDetailsService._catalog_revision(
            session, bundle, revision_number
        )
        if revision is None:
            raise CatalogNotFoundError(NOT_FOUND_DETAIL)
        if revision.snapshot_path:
            facts = AgentDetailsService._facts_from_revision(session, bundle, revision)
            custom = AgentDetailsService._custom_from_snapshot(revision)
        else:
            facts = AgentDetailsService._facts_from_desktop_commit(bundle, revision)
            custom = AgentDetailsService._custom_from_commit(bundle, revision)
        return _answer(facts, custom, revision.revision_number)

    @staticmethod
    def _catalog_revision(
        session: Session, bundle: AgentBundle, revision_number: int | None
    ) -> AgentBundleRevision | None:
        query = select(AgentBundleRevision).where(
            AgentBundleRevision.bundle_id == bundle.id,
            col(AgentBundleRevision.origin).in_(CATALOG_REVISION_ORIGINS),
        )
        if revision_number is not None:
            return session.exec(
                query.where(AgentBundleRevision.revision_number == revision_number)
            ).first()
        if bundle.latest_revision_id is not None:
            latest = session.get(AgentBundleRevision, bundle.latest_revision_id)
            if latest is not None and latest.origin in CATALOG_REVISION_ORIGINS:
                return latest
        return session.exec(
            query.order_by(col(AgentBundleRevision.revision_number).desc())
        ).first()

    # ── Agent ──────────────────────────────────────────────────────

    @staticmethod
    def _readable_agent(session: Session, user: User, agent_id: uuid.UUID) -> Agent:
        """The agent when the caller owns it (or is an active superuser).
        Raises :class:`AgentDetailsNotFoundError` otherwise."""
        agent = session.get(Agent, agent_id)
        allowed = agent is not None and (
            agent.owner_id == user.id or (user.is_superuser and user.is_active)
        )
        if not allowed:
            raise AgentDetailsNotFoundError(AGENT_NOT_FOUND_DETAIL)
        return agent

    @staticmethod
    def _active_environment(
        session: Session, agent: Agent
    ) -> AgentEnvironment | None:
        return (
            session.get(AgentEnvironment, agent.active_environment_id)
            if agent.active_environment_id
            else None
        )

    @staticmethod
    def for_agent(
        session: Session, user: User, agent_id: uuid.UUID
    ) -> AgentDetailsPublic:
        """Details of an agent the caller owns (or any agent, for an active
        superuser). Raises :class:`AgentDetailsNotFoundError` otherwise."""
        agent = AgentDetailsService._readable_agent(session, user, agent_id)
        env = AgentDetailsService._active_environment(session, agent)
        installed = AgentDetailsService._installed_revision(session, agent)
        facts = AgentDetailsService._facts_from_agent(session, agent, env, installed)
        if installed is not None:
            if installed.snapshot_path:
                custom = AgentDetailsService._custom_from_snapshot(installed)
            else:
                bundle = session.get(AgentBundle, installed.bundle_id)
                custom = (
                    AgentDetailsService._custom_from_commit(bundle, installed)
                    if bundle is not None
                    else NO_CUSTOM
                )
            return _answer(facts, custom, installed.revision_number)
        return _answer(facts, AgentDetailsService._custom_from_cache(env), None)

    @staticmethod
    async def refresh_for_agent(
        session: Session, user: User, agent_id: uuid.UUID
    ) -> AgentDetailsPublic:
        """:meth:`for_agent` after a fresh read of the live custom file.

        The read happens only for a live agent (not an installed bundle, whose
        file is its installed revision's) whose active environment is
        ``running``; it bypasses the post-action rate limit, never starts an
        environment and is bounded by ``REFRESH_TIMEOUT_SECONDS``. A stopped
        environment, a timeout or an adapter error answers from the cache.
        Raises :class:`AgentDetailsNotFoundError` like :meth:`for_agent`.
        """
        from starlette.concurrency import run_in_threadpool

        from app.services.agents.agent_details.cache import AgentDetailsCacheService

        agent = AgentDetailsService._readable_agent(session, user, agent_id)
        env = AgentDetailsService._active_environment(session, agent)
        if (
            env is not None
            and env.status == "running"
            and AgentDetailsService._installed_revision(session, agent) is None
        ):
            await AgentDetailsCacheService.fetch_bounded(env, db_session=session)
        return await run_in_threadpool(
            AgentDetailsService.for_agent, session, user, agent_id
        )

    @staticmethod
    def _installed_revision(
        session: Session, agent: Agent
    ) -> AgentBundleRevision | None:
        """The installed revision of an installed bundle (not a publisher
        install); ``None`` means the agent is a live workspace."""
        if (
            agent.bundle_uuid is None
            or agent.is_publisher_install
            or agent.installed_revision_id is None
        ):
            return None
        return session.get(AgentBundleRevision, agent.installed_revision_id)

    # ── Publish ────────────────────────────────────────────────────

    @staticmethod
    def publish_notices(revision: AgentBundleRevision) -> list[str]:
        """One finished sentence per problem with the custom file the new
        snapshot carries, for the publisher (non-blocking)."""
        resolution = AgentDetailsService._custom_from_snapshot(revision)
        winner = resolution.winner_path
        if winner == DETAILS_HTML_PATH:
            if "both_present" in resolution.warnings:
                return [
                    f"Both {DETAILS_HTML_PATH} and {DETAILS_MD_PATH} exist. People see the "
                    "HTML page; the markdown file is ignored."
                ]
            return []
        notices = []
        for path, code in resolution.rejected.items():
            fallback = (
                winner
                if winner is not None and winner != path
                else "the generated summary"
            )
            notices.append(
                f"{path} {_REJECTION_REASONS[code]}, so people see {fallback} instead."
            )
        return notices

    # ── Custom file sources ────────────────────────────────────────

    @staticmethod
    def _custom_from_snapshot(revision: AgentBundleRevision) -> CustomResolution:
        workspace = _snapshot_workspace(revision)
        if workspace is None:
            return NO_CUSTOM
        return resolve_custom(
            _probe_snapshot_file(workspace, DETAILS_HTML_PATH, MAX_DETAILS_BYTES),
            _probe_snapshot_file(workspace, DETAILS_MD_PATH, MAX_DETAILS_BYTES),
        )

    @staticmethod
    def _custom_from_commit(
        bundle: AgentBundle, revision: AgentBundleRevision
    ) -> CustomResolution:
        repo_id, sha = bundle.git_repo_id, revision.git_commit_sha
        return resolve_custom(
            _read_blob(repo_id, sha, DETAILS_HTML_PATH, MAX_DETAILS_BYTES),
            _read_blob(repo_id, sha, DETAILS_MD_PATH, MAX_DETAILS_BYTES),
        )

    @staticmethod
    def _custom_from_cache(env: AgentEnvironment | None) -> CustomResolution:
        """The resolved winner the cache service stored (raw, not normalised)."""
        if env is None:
            return NO_CUSTOM
        warnings = [w for w in env.agent_details_warnings or [] if isinstance(w, str)]
        fmt = env.agent_details_format
        if fmt in ("html", "markdown") and env.agent_details_content:
            return CustomResolution(
                format=fmt, text=env.agent_details_content, warnings=warnings
            )
        return CustomResolution(warnings=warnings)

    # ── Fact collectors ────────────────────────────────────────────

    @staticmethod
    def _facts_from_revision(
        session: Session, bundle: AgentBundle, revision: AgentBundleRevision
    ) -> DetailsFacts:
        """A cloud catalog version: the revision row and its snapshot tree.
        No webhooks or handovers: a revision does not snapshot them."""
        workspace = _snapshot_workspace(revision)
        commands_raw = _decode(
            _probe_snapshot_file(
                workspace, CLI_COMMANDS_FILE_PATH, MAX_CLI_COMMANDS_BYTES
            )
        )
        skills, dashboards = _skills_summary(revision.skills_summary)
        plugins: list[tuple[str, str | None]] = []
        mcp_servers: list[str] = []
        for spec in _named(revision.plugin_specs, "plugin_name"):
            row = _plugin_row(
                session, _text(spec.get("marketplace_name")), spec["plugin_name"]
            )
            plugins.append(
                (spec["plugin_name"], row.description if row is not None else None)
            )
            mcp_servers += _mcp_names(row)
        return DetailsFacts(
            about=_text(revision.description) or _text(bundle.description),
            entrypoint=revision.entrypoint_prompt,
            example_prompts=_strings(revision.example_prompts),
            commands=_commands_from_text(commands_raw),
            schedules=[
                (
                    s["name"],
                    describe_cron(s.get("cron_string")),
                    not bool(s.get("enabled", True)),
                )
                for s in _named(revision.schedules)
            ],
            skills=skills,
            plugins=plugins,
            credentials=_credentials(revision.required_credential_specs),
            mcp_servers=mcp_servers,
            offers=Offers(
                webapp=bool(revision.webapp_enabled),
                dashboards=dashboards,
                agent_api=bool(revision.agent_api_enabled),
            ),
            release_notes=revision.release_notes,
        )

    @staticmethod
    def _facts_from_desktop_commit(
        bundle: AgentBundle, revision: AgentBundleRevision
    ) -> DetailsFacts:
        """A desktop catalog version: the full ``cinna-agent.json`` and the
        ``docs/`` blobs at the version's commit (``revision.manifest`` is a
        projection without schedules, handovers, features or MCP servers)."""
        repo_id, sha = bundle.git_repo_id, revision.git_commit_sha
        manifest: dict = {}
        raw_manifest = _decode(
            _read_blob(repo_id, sha, MANIFEST_PATH, MAX_DESKTOP_MANIFEST_BYTES)
        )
        if raw_manifest:
            try:
                parsed = json.loads(raw_manifest)
                manifest = parsed if isinstance(parsed, dict) else {}
            except ValueError:
                manifest = {}

        prompts = (
            manifest.get("prompts") if isinstance(manifest.get("prompts"), dict) else {}
        )
        entrypoint_path = _text(prompts.get("entrypoint")) or DEFAULT_ENTRYPOINT_PATH
        entrypoint = _decode(
            _read_blob(repo_id, sha, entrypoint_path, MAX_ENTRYPOINT_BYTES)
        )
        commands_raw = _decode(
            _read_blob(repo_id, sha, CLI_COMMANDS_FILE_PATH, MAX_CLI_COMMANDS_BYTES)
        )
        skills, dashboards = _skills_summary(revision.skills_summary)
        features = (
            manifest.get("features")
            if isinstance(manifest.get("features"), dict)
            else {}
        )
        return DetailsFacts(
            about=_text(revision.description) or _text(bundle.description),
            entrypoint=entrypoint,
            example_prompts=_strings(manifest.get("example_prompts")),
            commands=_commands_from_text(commands_raw),
            schedules=[
                (
                    s["name"],
                    describe_cron(s.get("cron_string")),
                    not bool(s.get("enabled", True)),
                )
                for s in _named(manifest.get("schedules"))
            ],
            skills=skills,
            plugins=[
                (p["name"], _text(p.get("description")))
                for p in _named(manifest.get("marketplace_plugins"))
            ],
            credentials=_credentials(revision.required_credential_specs),
            mcp_servers=[s["name"] for s in _named(manifest.get("mcp_servers"))],
            offers=Offers(
                webapp=features.get("webapp") is True,
                dashboards=dashboards,
                agent_api=features.get("agent_api") is True,
                handovers=[
                    h["target_slug"]
                    for h in _named(manifest.get("handovers"), "target_slug")
                    if not h.get("target_kind")
                ],
            ),
            release_notes=revision.release_notes,
        )

    @staticmethod
    def _facts_from_agent(
        session: Session,
        agent: Agent,
        env: AgentEnvironment | None,
        installed: AgentBundleRevision | None,
    ) -> DetailsFacts:
        """The live ``Agent`` row and its links, plus the env caches.
        Credentials of an installed bundle are its installed revision's slots
        (the live links point at the installer's own credentials)."""
        from app.services.agents.agent_scheduler_service import AgentSchedulerService

        skills: list[tuple[str, str | None]] = []
        dashboards: list[str] = []
        for entry in (env.skills_parsed if env is not None else None) or []:
            if not isinstance(entry, dict) or not _text(entry.get("name")):
                continue
            if entry.get("source", "local") not in _OWN_SKILL_SOURCES:
                continue
            skills.append((entry["name"], _text(entry.get("description"))))
            if entry.get("has_dashboards"):
                dashboards.append(entry["name"])

        plugins, mcp_servers = AgentDetailsService._live_plugins(session, agent)
        webhooks = session.exec(
            select(AgentWebhook.name)
            .where(AgentWebhook.agent_id == agent.id, AgentWebhook.enabled == True)  # noqa: E712
            .order_by(AgentWebhook.name)
        ).all()
        handovers = session.exec(
            select(Agent.name)
            .join(AgentHandoverConfig, AgentHandoverConfig.target_agent_id == Agent.id)
            .where(
                AgentHandoverConfig.source_agent_id == agent.id,
                AgentHandoverConfig.enabled == True,  # noqa: E712
            )
            .order_by(Agent.name)
        ).all()

        return DetailsFacts(
            about=agent.description,
            entrypoint=agent.entrypoint_prompt,
            example_prompts=_strings(agent.example_prompts),
            commands=(
                [
                    (c.name, c.description)
                    for c in CLICommandsService.get_cached_commands(env)
                ]
                if env is not None
                else []
            ),
            schedules=[
                (s.name, describe_cron(s.cron_string), not s.enabled)
                for s in AgentSchedulerService.get_agent_schedules(session, agent.id)
                if _text(s.name)
            ],
            skills=skills,
            plugins=plugins,
            credentials=AgentDetailsService._live_credentials(
                session, agent, installed
            ),
            mcp_servers=mcp_servers,
            offers=Offers(
                webapp=agent.webapp_enabled,
                dashboards=dashboards,
                agent_api=agent.agent_api_enabled,
                webhooks=list(webhooks),
                handovers=list(handovers),
            ),
        )

    @staticmethod
    def _live_plugins(
        session: Session, agent: Agent
    ) -> tuple[list[tuple[str, str | None]], list[str]]:
        """Enabled plugin links (catalog skill pins are skills, not plugins)."""
        links = session.exec(
            select(AgentPluginLink)
            .where(
                AgentPluginLink.agent_id == agent.id,
                AgentPluginLink.disabled == False,  # noqa: E712
                AgentPluginLink.source != PluginSource.catalog,
            )
            # Deterministic order: the summary, and so the ETag, must not move
            # between two reads of the same state.
            .order_by(
                col(AgentPluginLink.snapshot_plugin_name), col(AgentPluginLink.id)
            )
        ).all()
        plugins: list[tuple[str, str | None]] = []
        mcp_servers: list[str] = []
        for link in links:
            row = (
                session.get(LLMPluginMarketplacePlugin, link.plugin_id)
                if link.plugin_id is not None
                else _plugin_row(
                    session, link.snapshot_marketplace_name, link.snapshot_plugin_name
                )
            )
            name = (row.name if row is not None else None) or link.snapshot_plugin_name
            if not _text(name):
                continue
            config = (
                link.snapshot_config if isinstance(link.snapshot_config, dict) else {}
            )
            description = (row.description if row is not None else None) or _text(
                config.get("description")
            )
            plugins.append((name, description))
            mcp_servers += _mcp_names(row)
        plugins.sort(key=lambda entry: entry[0].lower())
        return plugins, mcp_servers

    @staticmethod
    def _live_credentials(
        session: Session, agent: Agent, installed: AgentBundleRevision | None
    ) -> list[tuple[str, str | None, str | None, str | None]]:
        if installed is not None:
            return _credentials(installed.required_credential_specs)
        from app.services.bundles.publish_service import PublishService

        try:
            return _credentials(PublishService.collect_credential_specs(session, agent))
        except Exception as exc:  # noqa: BLE001 — a summary line must not fail the page
            logger.warning(
                "agent_details: credential specs for agent %s failed: %s", agent.id, exc
            )
            return []
