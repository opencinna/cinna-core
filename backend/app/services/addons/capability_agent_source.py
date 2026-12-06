"""Capability search, ``agent`` rows (plan §2): three sub-kinds in one list.

- ``own_agent`` (``agent:<id>``): the caller's other active agents; the action
  is ``delegate``.
- ``discoverable_agent`` (``agent-connector:<connector id>``): agents someone
  shared with the caller through an agent2agent MCP connector; the action is
  ``connect``. ``publisher.name`` is the sharer.
- ``catalog_agent`` (``catalog-agent:<bundle_id>``): cloud bundles from the
  agent catalog the caller has not installed; the action is ``install_agent``.

Rows are ranked per query token on name and description (exact name, name
prefix, name contains, description contains); rows no token hits are dropped.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass

from sqlmodel import Session, select

from app.core.config import settings
from app.models.addons.capabilities import (
    CapabilityAgentInfo,
    CapabilityRow,
    CapabilitySource,
)
from app.models.addons.directory import DirectoryPublisher
from app.models.agents.agent import Agent
from app.models.bundles.catalog import CatalogEntryPublic
from app.models.credentials.credential import Credential, CredentialType
from app.models.credentials.link_models import AgentCredentialLink
from app.models.users.user import User
from app.services.addons.addon_directory_service import AddonDirectoryService
from app.services.bundles.bundle_service import BundleService
from app.services.bundles.catalog_service import CatalogService
from app.services.mcp_providers.mcp_provider_service import MCPProviderService

logger = logging.getLogger(__name__)

OWN_AGENT_PREFIX = "agent:"
AGENT_CONNECTOR_PREFIX = "agent-connector:"
CATALOG_AGENT_PREFIX = "catalog-agent:"
AGENT_REF_PREFIXES: tuple[str, ...] = (
    OWN_AGENT_PREFIX,
    AGENT_CONNECTOR_PREFIX,
    CATALOG_AGENT_PREFIX,
)

OWN_AGENTS_SOURCE = CapabilitySource(
    type="own_agents", id="core-own-agents", name="Your agents", trust="catalog"
)
AGENT_CONNECTORS_SOURCE = CapabilitySource(
    type="agent_connector",
    id="core-agent-connectors",
    name="Shared agents",
    trust="catalog",
)
AGENT_CATALOG_SOURCE = CapabilitySource(
    type="agent_catalog", id="core-agent-catalog", name="Agent catalog", trust="catalog"
)

#: Tie-break between sub-kinds of equal rank.
_SUB_KIND_ORDER = {"own_agent": 0, "discoverable_agent": 1, "catalog_agent": 2}
_SUMMARY_MAX = 500


def is_agent_ref(ref: str) -> bool:
    return ref.startswith(AGENT_REF_PREFIXES)


def normalise_url(url: str) -> str:
    return url.strip().rstrip("/").lower()


def linked_mcp_endpoints(session: Session, agent: Agent) -> set[str]:
    """Normalised endpoint URLs of the MCP_PROVIDER credentials linked to ``agent``."""
    from app.services.credentials.credentials_service import CredentialsService

    credentials = session.exec(
        select(Credential)
        .join(AgentCredentialLink, AgentCredentialLink.credential_id == Credential.id)
        .where(AgentCredentialLink.agent_id == agent.id)
        .where(Credential.type == CredentialType.MCP_PROVIDER)
        .where(Credential.owner_id == agent.owner_id)
    ).all()
    endpoints: set[str] = set()
    for credential in credentials:
        try:
            data = CredentialsService.decrypt_credential_data(session, credential)
        except Exception:  # an unreadable row is "not this endpoint"
            logger.warning("Could not read mcp_provider credential %s", credential.id)
            continue
        url = data.get("endpoint_url")
        if isinstance(url, str):
            endpoints.add(normalise_url(url))
    return endpoints


def _web_url(path: str) -> str:
    return f"{settings.FRONTEND_HOST.rstrip('/')}{path}"


@dataclass(frozen=True)
class _Candidate:
    row: CapabilityRow
    description: str


class CapabilityAgentSource:
    # ── Public entry points ────────────────────────────────────────────

    @staticmethod
    def search(
        session: Session,
        user: User,
        q: str,
        agent: Agent | None,
        limit: int,
    ) -> list[CapabilityRow]:
        """Agent rows for ``q``, best first, at most ``limit``."""
        candidates = (
            CapabilityAgentSource._own_agents(session, user, agent)
            + CapabilityAgentSource._discoverable_agents(session, user, agent)
            + CapabilityAgentSource._catalog_agents(session, user)
        )
        return [c.row for c in CapabilityAgentSource._rank(candidates, q)[:limit]]

    @staticmethod
    def resolve(
        session: Session, user: User, ref: str, agent: Agent | None
    ) -> CapabilityRow | None:
        """The row ``ref`` names, or ``None`` when the caller can't see it."""
        if ref.startswith(OWN_AGENT_PREFIX):
            return CapabilityAgentSource._resolve_own(
                session, user, ref[len(OWN_AGENT_PREFIX) :], agent
            )
        if ref.startswith(AGENT_CONNECTOR_PREFIX):
            return CapabilityAgentSource._resolve_connector(
                session, user, ref[len(AGENT_CONNECTOR_PREFIX) :], agent
            )
        if ref.startswith(CATALOG_AGENT_PREFIX):
            return CapabilityAgentSource._resolve_catalog(
                session, user, ref[len(CATALOG_AGENT_PREFIX) :]
            )
        return None

    # ── Ranking ────────────────────────────────────────────────────────

    @staticmethod
    def _rank(candidates: list[_Candidate], q: str) -> list[_Candidate]:
        tokens = AddonDirectoryService.search_tokens(q)
        if not tokens and q.strip():
            tokens = [q.strip().lower()]
        scored: list[tuple[int, int, int, str, _Candidate]] = []
        for candidate in candidates:
            tiers = [
                tier
                for token in tokens
                if (tier := CapabilityAgentSource._tier(candidate, token)) is not None
            ]
            if tiers:
                row = candidate.row
                sub_kind = row.agent.sub_kind if row.agent else "catalog_agent"
                scored.append(
                    (
                        min(tiers),
                        -len(tiers),
                        _SUB_KIND_ORDER[sub_kind],
                        row.title.lower(),
                        candidate,
                    )
                )
        scored.sort(key=lambda item: item[:4])
        return [item[4] for item in scored]

    @staticmethod
    def _tier(candidate: _Candidate, token: str) -> int | None:
        names = {candidate.row.name.lower(), candidate.row.title.lower()}
        if token in names:
            return 0
        if any(name.startswith(token) for name in names):
            return 1
        if any(token in name for name in names):
            return 2
        if token in candidate.description.lower():
            return 3
        return None

    # ── own_agent ──────────────────────────────────────────────────────

    @staticmethod
    def _own_agents(
        session: Session, user: User, agent: Agent | None
    ) -> list[_Candidate]:
        query = select(Agent).where(
            Agent.owner_id == user.id,
            Agent.is_active == True,  # noqa: E712
        )
        if agent is not None:
            query = query.where(Agent.id != agent.id)
        return [
            CapabilityAgentSource._own_row(target)
            for target in session.exec(query.order_by(Agent.name)).all()
        ]

    @staticmethod
    def _resolve_own(
        session: Session, user: User, raw_id: str, agent: Agent | None
    ) -> CapabilityRow | None:
        target_id = _uuid(raw_id)
        if target_id is None:
            return None
        target = session.get(Agent, target_id)
        if (
            target is None
            or target.owner_id != user.id
            or not target.is_active
            or (agent is not None and target.id == agent.id)
        ):
            return None
        return CapabilityAgentSource._own_row(target).row

    @staticmethod
    def _own_row(target: Agent) -> _Candidate:
        description = target.description or ""
        return _Candidate(
            row=CapabilityRow(
                ref=f"{OWN_AGENT_PREFIX}{target.id}",
                kind="agent",
                name=target.name,
                title=target.name,
                summary=description[:_SUMMARY_MAX] or None,
                publisher=DirectoryPublisher(name=None, verified=False),
                source=OWN_AGENTS_SOURCE,
                agent=CapabilityAgentInfo(sub_kind="own_agent", agent_id=target.id),
                web_url=_web_url(f"/agent/{target.id}"),
                installed_state=None,
                actions=["delegate"],
            ),
            description=description,
        )

    # ── discoverable_agent ─────────────────────────────────────────────

    @staticmethod
    def _discoverable_agents(
        session: Session, user: User, agent: Agent | None
    ) -> list[_Candidate]:
        discoverable = MCPProviderService.list_discoverable_agents(
            session, user, consumer_agent_id=agent.id if agent is not None else None
        )
        if not discoverable:
            return []
        producers = {
            a.id: a
            for a in session.exec(
                select(Agent).where(Agent.id.in_({d.agent_id for d in discoverable}))
            ).all()
        }
        shared = [
            (d, producers[d.agent_id])
            for d in discoverable
            if d.agent_id in producers and producers[d.agent_id].owner_id != user.id
        ]
        if not shared:
            return []
        owners = {
            u.id: u
            for u in session.exec(
                select(User).where(User.id.in_({p.owner_id for _, p in shared}))
            ).all()
        }
        endpoints = linked_mcp_endpoints(session, agent) if agent is not None else None
        return [
            CapabilityAgentSource._connector_row(
                producer, d.connector_id, owners.get(producer.owner_id), endpoints
            )
            for d, producer in shared
        ]

    @staticmethod
    def _resolve_connector(
        session: Session, user: User, raw_id: str, agent: Agent | None
    ) -> CapabilityRow | None:
        connector_id = _uuid(raw_id)
        if connector_id is None:
            return None
        for candidate in CapabilityAgentSource._discoverable_agents(
            session, user, agent
        ):
            info = candidate.row.agent
            if info is not None and info.connector_id == connector_id:
                return candidate.row
        return None

    @staticmethod
    def _connector_row(
        producer: Agent,
        connector_id: uuid.UUID,
        owner: User | None,
        endpoints: set[str] | None,
    ) -> _Candidate:
        if endpoints is None:
            state, actions = None, ["connect"]
        elif (
            normalise_url(MCPProviderService.build_endpoint_url(connector_id))
            in endpoints
        ):
            state, actions = "installed", []
        else:
            state, actions = "not_installed", ["connect"]
        sharer = (owner.full_name or owner.email) if owner is not None else None
        description = producer.description or ""
        return _Candidate(
            row=CapabilityRow(
                ref=f"{AGENT_CONNECTOR_PREFIX}{connector_id}",
                kind="agent",
                name=producer.name,
                title=producer.name,
                summary=description[:_SUMMARY_MAX] or None,
                publisher=DirectoryPublisher(name=sharer, verified=False),
                source=AGENT_CONNECTORS_SOURCE,
                agent=CapabilityAgentInfo(
                    sub_kind="discoverable_agent",
                    agent_id=producer.id,
                    connector_id=connector_id,
                ),
                web_url=None,
                installed_state=state,
                actions=actions,
            ),
            description=description,
        )

    # ── catalog_agent ──────────────────────────────────────────────────

    @staticmethod
    def _catalog_agents(session: Session, user: User) -> list[_Candidate]:
        return [
            CapabilityAgentSource._catalog_row(entry)
            for entry in CatalogService.list_for_user(session, user)
            if not entry.is_installed
        ]

    @staticmethod
    def _resolve_catalog(
        session: Session, user: User, bundle_id: str
    ) -> CapabilityRow | None:
        bundle = BundleService.get_bundle_by_id(session, bundle_id)
        if bundle is None or not CatalogService.user_can_install(session, bundle, user):
            return None
        entry = CatalogService.get_for_user(session, bundle_id, user)
        if entry is None:
            return None
        return CapabilityAgentSource._catalog_row(entry).row

    @staticmethod
    def _catalog_row(entry: CatalogEntryPublic) -> _Candidate:
        description = entry.description or ""
        installed = entry.is_installed
        return _Candidate(
            row=CapabilityRow(
                ref=f"{CATALOG_AGENT_PREFIX}{entry.bundle_id}",
                kind="agent",
                name=entry.bundle_id,
                title=entry.display_name,
                summary=description[:_SUMMARY_MAX] or None,
                publisher=DirectoryPublisher(
                    name=entry.publisher_name,
                    verified=entry.publisher_email_confirmed,
                ),
                source=AGENT_CATALOG_SOURCE,
                version=entry.latest_version,
                agent=CapabilityAgentInfo(
                    sub_kind="catalog_agent", bundle_id=entry.bundle_id
                ),
                web_url=_web_url(f"/catalog/agents/install/{entry.bundle_id}"),
                installed_state="installed" if installed else "not_installed",
                actions=[] if installed else ["install_agent"],
            ),
            description=description,
        )


def _uuid(raw: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None
