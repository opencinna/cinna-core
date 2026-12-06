"""Capability search (plan §1): the addons directory index, ranked per token.

Reuses :meth:`AddonDirectoryService.index_for` (the cached per-user index),
keeps only ``ready`` rows a target can run, ranks them with
:meth:`AddonDirectoryService.rank_terms` and maps each to a
:class:`CapabilityRow`. With an agent, each row also says whether the agent
already carries it and what the next action is.
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass

from sqlmodel import Session, select

from app.models.addons.capabilities import (
    CapabilityAdd,
    CapabilityCredential,
    CapabilityItem,
    CapabilityPolicy,
    CapabilityRequires,
    CapabilityRow,
    CapabilitySearchPublic,
    CapabilitySource,
)
from app.models.addons.directory import DirectoryEntry, DirectoryMcpInstall
from app.models.agents.addons import AddonPublic, AgentAddonsPublic
from app.models.agents.agent import Agent
from app.models.credentials.credential import Credential, CredentialType
from app.models.credentials.link_models import AgentCredentialLink
from app.models.users.user import User
from app.services.addons.addon_directory_service import (
    CATALOG_SOURCE_ID,
    MCP_DIRECTORY_SOURCE_ID,
    AddonDirectoryService,
    _Indexed,
)
from app.services.server_config.server_config_service import ServerConfigService

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 10
MAX_LIMIT = 50
ALL_KINDS: tuple[str, ...] = ("plugin", "skill", "mcp")


@dataclass(frozen=True)
class ResolvedCapability:
    """A ref looked up in the caller's index: the entry and its source facts."""

    indexed: _Indexed

    @property
    def entry(self) -> DirectoryEntry:
        return self.indexed.entry

    def runnable_on(self, runs_on: str) -> bool:
        return CapabilitySearchService.runnable(self.indexed, runs_on)


def ref_of(entry: DirectoryEntry) -> str:
    return f"{entry.ref.source}:{entry.ref.id}"


class CapabilitySearchService:
    # ── Public entry points ────────────────────────────────────────────

    @staticmethod
    def search(
        session: Session,
        user: User,
        *,
        q: str,
        kinds: list[str] | None = None,
        agent: Agent | None = None,
        runs_on: str = "cloud",
        limit: int = DEFAULT_LIMIT,
    ) -> CapabilitySearchPublic:
        wanted = set(kinds or ALL_KINDS)
        rows = [
            row
            for row in AddonDirectoryService.index_for(session, user)
            if row.entry.kind in wanted
            and row.entry.status == "ready"
            and CapabilitySearchService.runnable(row, runs_on)
        ]
        by_ref = {ref_of(row.entry): row for row in rows}
        ranked = AddonDirectoryService.rank_terms([row.entry for row in rows], q)
        page = [by_ref[ref_of(entry)] for entry in ranked[: max(1, min(limit, MAX_LIMIT))]]
        data = CapabilitySearchService.rows_for(session, user, page, agent=agent)
        return CapabilitySearchPublic(
            data=data,
            count=len(data),
            policy=CapabilitySearchService.policy(session),
        )

    @staticmethod
    def find(session: Session, user: User, ref: str) -> ResolvedCapability | None:
        """The index entry ``ref`` names, if the caller can see it (any status)."""
        source, sep, entry_id = ref.partition(":")
        if not sep or not entry_id:
            return None
        for row in AddonDirectoryService.index_for(session, user):
            if row.entry.ref.source == source and row.entry.ref.id == entry_id:
                return ResolvedCapability(row)
        return None

    @staticmethod
    def resolve(
        session: Session,
        user: User,
        ref: str,
        *,
        agent: Agent | None = None,
        runs_on: str = "cloud",
    ) -> CapabilityRow | None:
        """One row, or ``None`` when ``ref`` is not visible, ready and runnable."""
        found = CapabilitySearchService.find(session, user, ref)
        if (
            found is None
            or found.entry.status != "ready"
            or not found.runnable_on(runs_on)
        ):
            return None
        return CapabilitySearchService.rows_for(
            session, user, [found.indexed], agent=agent
        )[0]

    @staticmethod
    def policy(session: Session) -> CapabilityPolicy:
        config = ServerConfigService.get_or_create(session)
        return CapabilityPolicy(agent_proposals=config.addons_agent_proposals)

    # ── Rules ──────────────────────────────────────────────────────────

    @staticmethod
    def runnable(row: _Indexed, runs_on: str) -> bool:
        if runs_on == "desktop":
            return row.desktop_runnable
        return row.cloud_runnable

    # ── Mapping ────────────────────────────────────────────────────────

    @staticmethod
    def rows_for(
        session: Session,
        user: User,
        page: list[_Indexed],
        *,
        agent: Agent | None,
    ) -> list[CapabilityRow]:
        installed = (
            _InstalledStateReader(session, agent, user, page) if agent is not None else None
        )
        result: list[CapabilityRow] = []
        for row in page:
            item = CapabilitySearchService.item_of(row)
            state = installed.state_of(row.entry) if installed is not None else None
            result.append(
                CapabilityRow(
                    **item.model_dump(),
                    installed_state=state,
                    actions=CapabilitySearchService._actions(row.entry.kind, state),
                )
            )
        return result

    @staticmethod
    def item_of(row: _Indexed) -> CapabilityItem:
        entry = row.entry
        return CapabilityItem(
            ref=ref_of(entry),
            kind=entry.kind,
            name=entry.name,
            title=entry.title,
            summary=entry.summary,
            publisher=entry.publisher,
            source=CapabilitySearchService._source(row),
            version=entry.version,
            digest=entry.digest,
            adds=CapabilitySearchService._adds(entry),
            requires=CapabilityRequires(
                credentials=[
                    CapabilityCredential(
                        slot=c.slot,
                        type=c.type,
                        description=c.description,
                        oauth_app=c.oauth_app,
                    )
                    for c in entry.requires.credentials
                ]
            ),
            runs_code=entry.runs_code,
        )

    @staticmethod
    def _source(row: _Indexed) -> CapabilitySource:
        if row.source_id == CATALOG_SOURCE_ID:
            return CapabilitySource(
                type="catalog", id=row.source_id, name=row.source_name, trust="catalog"
            )
        if row.source_id == MCP_DIRECTORY_SOURCE_ID:
            return CapabilitySource(
                type="mcp_directory",
                id=row.source_id,
                name=row.source_name,
                trust="public",
            )
        return CapabilitySource(
            type="marketplace", id=row.source_id, name=row.source_name, trust="admin"
        )

    @staticmethod
    def _adds(entry: DirectoryEntry) -> list[CapabilityAdd]:
        components = entry.components
        if entry.kind == "mcp":
            return [CapabilityAdd(type="mcp_server", name=entry.name)]
        adds: list[CapabilityAdd] = []
        if components is not None:
            adds += [CapabilityAdd(type="skill", name=s.name) for s in components.skills]
            adds += [CapabilityAdd(type="command", name=c) for c in components.commands]
            adds += [CapabilityAdd(type="agent", name=a) for a in components.agents]
            adds += [
                CapabilityAdd(type="mcp_server", name=m.name)
                for m in components.mcp_servers
            ]
            if components.hooks is not None and components.hooks.events:
                adds.append(
                    CapabilityAdd(type="hooks", name=", ".join(components.hooks.events))
                )
        if not adds and entry.kind == "skill":
            adds.append(CapabilityAdd(type="skill", name=entry.name))
        return adds

    @staticmethod
    def _actions(kind: str, state: str | None) -> list[str]:
        if state == "installed_needs_setup":
            return ["finish_setup"]
        if state == "installed":
            return []
        return ["connect"] if kind == "mcp" else ["install"]


class _InstalledStateReader:
    """Installed state of index rows on one agent, built once per call."""

    def __init__(
        self, session: Session, agent: Agent, user: User, page: list[_Indexed]
    ) -> None:
        self._session = session
        self._agent = agent
        self._user = user
        needs_addons = any(row.entry.kind != "mcp" for row in page)
        needs_mcp = any(row.entry.kind == "mcp" for row in page)
        self._addons = self._build_addons() if needs_addons else None
        self._mcp_endpoints = self._linked_mcp_endpoints() if needs_mcp else set()

    def _build_addons(self) -> AgentAddonsPublic:
        # Local import: the addons projection imports half the plugin stack.
        from app.services.agents.addons_service import AddonsService

        return AddonsService.build(self._session, self._agent, self._user)

    def _linked_mcp_endpoints(self) -> set[str]:
        from app.services.credentials.credentials_service import CredentialsService

        credentials = self._session.exec(
            select(Credential)
            .join(AgentCredentialLink, AgentCredentialLink.credential_id == Credential.id)
            .where(AgentCredentialLink.agent_id == self._agent.id)
            .where(Credential.type == CredentialType.MCP_PROVIDER)
            .where(Credential.owner_id == self._agent.owner_id)
        ).all()
        endpoints: set[str] = set()
        for credential in credentials:
            try:
                data = CredentialsService.decrypt_credential_data(self._session, credential)
            except Exception:  # an unreadable row is "not this endpoint"
                logger.warning("Could not read mcp_provider credential %s", credential.id)
                continue
            url = data.get("endpoint_url")
            if isinstance(url, str):
                endpoints.add(_normalise_url(url))
        return endpoints

    def state_of(self, entry: DirectoryEntry) -> str:
        if entry.kind == "mcp":
            install = entry.install
            url = (
                install.mcp.url
                if isinstance(install, DirectoryMcpInstall) and install.mcp.url
                else None
            )
            if url and _normalise_url(url) in self._mcp_endpoints:
                return "installed"
            return "not_installed"
        addon = installed_addon_for(self._addons, entry.ref.source, entry.ref.id)
        if addon is None:
            return "not_installed"
        return "installed_needs_setup" if addon.credential_issues else "installed"


def installed_addon_for(
    addons: AgentAddonsPublic | None, source: str, entry_id: str
) -> AddonPublic | None:
    """The agent's addon row installed from directory entry ``source``/``entry_id``."""
    if addons is None:
        return None
    try:
        wanted = uuid.UUID(entry_id)
    except ValueError:
        return None
    for addon in addons.addons:
        link = addon.link
        if link is None:
            continue
        if source == "core-marketplace" and link.plugin_id == wanted:
            return addon
        if source == "core-catalog" and link.skill_package_id == wanted:
            return addon
    return None


def _normalise_url(url: str) -> str:
    return url.strip().rstrip("/").lower()
