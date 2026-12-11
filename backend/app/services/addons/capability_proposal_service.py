"""Capability proposals (plan §3–§6): the agent proposes, the user decides.

An agent in building mode calls ``capabilities_propose``; every call becomes a
``capability_proposal`` row — refusals included — holding a server-resolved
snapshot of the item (never the agent's wording, which is only ``reason`` and,
for a delegation, ``brief``). The user acts (install, connect, use in chat,
delegate, install as a new agent), dismisses, signs in, retries or undoes from
the chat card. Knowledge and agent proposals are never automatic.

State machine::

    create ─┬─ refused (final)
            ├─ proposed ──act──────► installing ─┬─► ready (final)
            │      └──dismiss──► dismissed        ├─► needs_signin ──refresh / skip──► ready
            ├─ installing (auto)                  └─► failed ──retry──► installing
            └─ needs_signin (already installed, setup missing)
    ready (auto) ──undo──► undone (final)
    proposed ──act use_in_chat──► ready (no server work)

Every change commits, then emits ``capability_proposal_updated`` to the
owner. ``ready``, ``failed``, ``dismissed`` and ``undone`` also post a
``[Cinna]`` user message to the session (the task-feedback pattern), so the
agent learns the outcome and continues.

Installs never run during the session's own stream (an OpenCode plugin sync
restarts the engine server and would kill it): a proposal installing while the
session streams waits in ``wait_turn`` until a ``STREAM_*`` end event.
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import HTTPException
from sqlmodel import Session, col, func, select

from app.core.db import create_session
from app.models.addons.capabilities import (
    AgentCapabilityProposeRequest,
    AgentCapabilityProposeResult,
    CapabilityItem,
    CapabilityPolicy,
    CapabilityProposal,
    CapabilityProposalPublic,
    CapabilityProposalsPublic,
    CapabilityRefusal,
    CapabilitySourceTrust,
    CapabilitySourceTrustCreate,
    CapabilitySourceTrustPublic,
    CapabilitySourceTrustsPublic,
)
from app.models.agents.agent import Agent
from app.models.credentials.credential import Credential
from app.models.events.event import EventType
from app.models.plugins.llm_plugin import AgentPluginLink, AgentPluginLinkCreate
from app.models.server_config.server_config import ServerConfig
from app.models.sessions.session import Session as ChatSession
from app.models.sessions.session import SessionMessage
from app.models.users.user import User
from app.services.addons.addon_directory_service import AddonDirectoryService
from app.services.addons.addon_install_service import AddonInstallService
from app.services.addons.capability_agent_source import is_agent_ref
from app.services.addons.capability_knowledge_source import is_knowledge_ref
from app.services.addons.capability_search_service import (
    CapabilitySearchService,
    ResolvedCapability,
    installed_addon_for,
)
from app.services.agents import run_gate
from app.services.events.event_service import event_service
from app.services.server_config.server_config_service import ServerConfigService
from app.utils import create_task_with_error_logging

logger = logging.getLogger(__name__)

#: Source trust levels that may install without a click, and that a user may
#: mark "always install from". Admin-curated marketplaces only (user answer 1).
AUTO_INSTALL_TRUSTS: frozenset[str] = frozenset({"admin"})

#: Open proposals one session may hold before the next is refused ``limit``.
MAX_OPEN_PROPOSALS = 5
#: Auto installs one session may make; the next downgrades to ``proposed``.
MAX_AUTO_PER_SESSION = 3
#: An ``installing`` proposal this long without an update is ``interrupted``.
STALE_INSTALL_AFTER = timedelta(minutes=15)

OPEN_STATES = ("proposed", "installing", "needs_signin")
CONTINUATION_STATES = frozenset({"ready", "failed", "dismissed", "undone"})
ADDON_STEPS = ("link", "credentials", "env_sync")
MCP_STEPS = ("connect",)
#: Steps of the server-run actions on agent proposals (§4.3).
AGENT_CONNECT_STEPS = ("connect",)
INSTALL_AGENT_STEPS = ("create_agent",)
DELEGATE_STEPS = ("handover",)
#: Kinds installed through the v1 install path (``/install`` or ``act``).
DIRECTORY_KINDS = frozenset({"plugin", "skill", "mcp"})
#: The action an ``agent`` row offers, by ``item.agent.sub_kind``.
_AGENT_ACTION_BY_SUB_KIND = {
    "own_agent": "delegate",
    "discoverable_agent": "connect",
    "catalog_agent": "install_agent",
}
#: The ``signin[].type`` of an MCP server connected with OAuth.
MCP_OAUTH_SIGNIN = "mcp_oauth"
CONTINUATION_PREFIX = "[Cinna] "

_REFUSAL_MESSAGES = {
    "not_found": "No capability with that ref is available to this agent.",
    "not_allowed": "{title} is not allowed by this server's addon policy.",
    "not_runnable": "{title} cannot run in the cloud environment.",
    "already_installed": "{title} is already installed and set up.",
    "conversation_mode": "Capabilities can be proposed only in building mode.",
    "limit": "This session already has too many open proposals.",
    "disabled": "Agent proposals are turned off on this server.",
}
_KIND_BY_SOURCE = {
    "core-catalog": "skill",
    "core-marketplace": "plugin",
    "core-mcp-directory": "mcp",
    "knowledge": "knowledge",
    "agent": "agent",
    "agent-connector": "agent",
    "catalog-agent": "agent",
}


class CapabilityToolError(Exception):
    """An agent-tool fault (``invalid_session``): ``isError`` on the tool."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


class _InstallFailure(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass(frozen=True)
class _ReusedInstall:
    """An existing link standing in for an install result (retry after env sync)."""

    link: AgentPluginLink
    provisioning: Any


@dataclass(frozen=True)
class _NoChange:
    changed: bool = False


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _http(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def offered_actions(kind: str, item: CapabilityItem | None) -> list[str]:
    """The actions a proposal of ``kind`` offers (§4.1); ``open`` is client-only."""
    if kind in ("plugin", "skill"):
        return ["install"]
    if kind == "mcp":
        return ["connect"]
    if kind == "knowledge":
        return ["use_in_chat", "open"]
    if kind == "agent" and item is not None and item.agent is not None:
        return [_AGENT_ACTION_BY_SUB_KIND[item.agent.sub_kind]]
    return []


def action_of(proposal: CapabilityProposal) -> str:
    """The action a proposal runs: the stored one, else the v1 default."""
    if proposal.action:
        return proposal.action
    return "connect" if proposal.kind == "mcp" else "install"


def _agent_sub_kind(item: CapabilityItem | None) -> str | None:
    return item.agent.sub_kind if item is not None and item.agent is not None else None


class CapabilityProposalService:
    #: Proposals whose install runs in this process right now.
    _running: set[uuid.UUID] = set()

    # ── Projection ─────────────────────────────────────────────────────

    @staticmethod
    def can_remember_source(
        config: ServerConfig, item: CapabilityItem | dict[str, Any] | None
    ) -> bool:
        """May the user mark this item's source "always install from"?

        The one rule behind both ``can_remember_source`` on the wire and the
        install route's ``source_not_trustable`` refusal.
        """
        if item is None or config.addons_agent_proposals != "auto_allowed":
            return False
        if not isinstance(item, CapabilityItem):
            item = CapabilityItem.model_validate(item)
        # Mirror the auto-install guards: no hooks, no stdio MCP server. An MCP
        # add without a transport (a snapshot older than D13a) counts as stdio.
        return (
            item.source.trust in AUTO_INSTALL_TRUSTS
            and item.kind in ("plugin", "skill")
            and not any(
                a.type == "hooks"
                or (a.type == "mcp_server" and a.transport in (None, "stdio"))
                for a in item.adds
            )
        )

    @staticmethod
    def to_public(
        config: ServerConfig, proposal: CapabilityProposal
    ) -> CapabilityProposalPublic:
        item = (
            CapabilityItem.model_validate(proposal.item) if proposal.item else None
        )
        refusal = (
            CapabilityRefusal(
                code=proposal.refusal_code,
                message=_REFUSAL_MESSAGES.get(proposal.refusal_code, "Not proposed.").format(
                    title=item.title if item else "This capability"
                ),
            )
            if proposal.refusal_code
            else None
        )
        return CapabilityProposalPublic(
            id=proposal.id,
            session_id=proposal.session_id,
            message_id=proposal.message_id,
            agent_id=proposal.agent_id,
            ref=proposal.ref,
            kind=proposal.kind,
            state=proposal.state,
            auto=proposal.auto,
            item=item,
            reason=proposal.reason,
            action=proposal.action,
            brief=proposal.brief,
            actions=(
                offered_actions(proposal.kind, item)
                if item and proposal.state == "proposed"
                else []
            ),
            refusal=refusal,
            progress=list(proposal.progress or []),
            signin=list(proposal.signin or []),
            outcome=proposal.outcome,
            error=proposal.error,
            can_undo=bool(
                proposal.auto
                and proposal.state == "ready"
                and (proposal.outcome or {}).get("link_id")
            ),
            can_remember_source=CapabilityProposalService.can_remember_source(
                config, item
            ),
            created_at=proposal.created_at,
            updated_at=proposal.updated_at,
        )

    # ── Agent tool: propose ────────────────────────────────────────────

    @staticmethod
    def check_session(
        db: Session, *, agent: Agent, owner: User, session_id: uuid.UUID
    ) -> ChatSession:
        chat = db.get(ChatSession, session_id)
        if chat is None or chat.agent_id != agent.id or chat.user_id != owner.id:
            raise CapabilityToolError(
                "invalid_session", "This session does not belong to this agent."
            )
        return chat

    @classmethod
    async def propose(
        cls,
        db: Session,
        *,
        agent: Agent,
        owner: User,
        body: AgentCapabilityProposeRequest,
    ) -> AgentCapabilityProposeResult:
        chat = cls.check_session(db, agent=agent, owner=owner, session_id=body.session_id)
        # Serialises parallel proposes for one session, so the open-proposal
        # and auto-install caps are counted against committed rows.
        db.exec(
            select(ChatSession)
            .where(ChatSession.id == chat.id)
            .with_for_update(key_share=True)
        ).first()
        config = ServerConfigService.get_or_create(db)
        source, _, _ = body.ref.partition(":")
        proposal = CapabilityProposal(
            session_id=chat.id,
            message_id=cls._streaming_message_id(db, chat.id),
            agent_id=agent.id,
            user_id=owner.id,
            ref=body.ref,
            kind=_KIND_BY_SOURCE.get(source, "plugin"),
            reason=body.reason,
            state="refused",
        )

        if is_knowledge_ref(body.ref) or is_agent_ref(body.ref):
            refusal = cls._propose_new_kind(
                db, config, chat, agent=agent, owner=owner, body=body, proposal=proposal
            )
        else:
            refusal = cls._propose_directory(
                db, config, chat, agent=agent, owner=owner, proposal=proposal
            )

        if refusal is not None:
            proposal.state = "refused"
            proposal.refusal_code = refusal

        db.add(proposal)
        db.commit()
        db.refresh(proposal)
        if proposal.state == "needs_signin":
            # Fills ``signin`` (and goes to ``ready`` if setup is complete
            # after all); emits either way.
            await cls._recheck_signin(db, proposal, agent=agent, owner=owner)
        else:
            await cls._emit(db, proposal)
        if proposal.state == "installing":
            cls._schedule_install(proposal.id)

        public = cls.to_public(config, proposal)
        if proposal.state == "refused":
            return AgentCapabilityProposeResult(
                status="refused", proposal_id=proposal.id, refusal=public.refusal
            )
        item = public.item
        return AgentCapabilityProposeResult(
            status="auto_installing" if proposal.auto else "proposed",
            proposal_id=proposal.id,
            title=item.title if item else None,
            version=item.version if item else None,
        )

    @classmethod
    def _propose_directory(
        cls,
        db: Session,
        config: ServerConfig,
        chat: ChatSession,
        *,
        agent: Agent,
        owner: User,
        proposal: CapabilityProposal,
    ) -> str | None:
        """Plugin, skill and mcp refs (v1): may install automatically."""
        # Resolved even when a precheck refuses, so the card can name the item.
        resolved = CapabilitySearchService.find(db, owner, proposal.ref)
        refusal = cls._precheck(db, config, chat) or cls._resolve_refusal(
            config, resolved
        )
        if resolved is not None:
            item = CapabilitySearchService.item_of(resolved.indexed)
            proposal.item = item.model_dump(mode="json")
            proposal.kind = item.kind
            proposal.source_id = item.source.id

        if refusal is None and resolved is not None:
            row = CapabilitySearchService.rows_for(
                db, owner, [resolved.indexed], agent=agent
            )[0]
            if row.installed_state == "installed":
                refusal = "already_installed"
            elif row.installed_state == "installed_needs_setup":
                proposal.state = "needs_signin"
            else:
                skipped = cls._auto_skip_reason(db, config, chat, resolved, proposal)
                if skipped is None:
                    proposal.state = "installing"
                    proposal.auto = True
                    proposal.action = action_of(proposal)
                    proposal.progress = cls._pending_steps(
                        proposal.kind, proposal.action
                    )
                else:
                    proposal.state = "proposed"
                    proposal.outcome = {"auto_skipped": skipped}
        return refusal

    @classmethod
    def _propose_new_kind(
        cls,
        db: Session,
        config: ServerConfig,
        chat: ChatSession,
        *,
        agent: Agent,
        owner: User,
        body: AgentCapabilityProposeRequest,
        proposal: CapabilityProposal,
    ) -> str | None:
        """Knowledge and agent refs (§4.1): resolved by their own sources.

        They never reach ``_auto_skip_reason``: the state is ``proposed``
        before any auto guard could run (D5).
        """
        row = CapabilitySearchService.resolve(db, owner, body.ref, agent=agent)
        item: CapabilityItem | None = None
        if row is not None:
            item = CapabilityItem.model_validate(
                row.model_dump(exclude={"installed_state", "actions"})
            )
            proposal.item = item.model_dump(mode="json")
            proposal.kind = item.kind
            proposal.source_id = item.source.id
        refusal = cls._precheck(db, config, chat)
        if refusal is not None:
            return refusal
        if row is None:
            return "not_found"
        if row.installed_state == "installed":
            return "already_installed"
        if _agent_sub_kind(item) == "own_agent":
            if not (body.brief or "").strip():
                # Releases the session lock taken in ``propose``.
                db.rollback()
                raise CapabilityToolError(
                    "invalid_input",
                    "brief is required to propose an agent for delegation.",
                )
            proposal.brief = body.brief
        proposal.state = "proposed"
        return None

    @staticmethod
    def _precheck(db: Session, config: ServerConfig, chat: ChatSession) -> str | None:
        if config.addons_agent_proposals == "off":
            return "disabled"
        if chat.mode != "building":
            return "conversation_mode"
        open_count = db.exec(
            select(func.count())
            .select_from(CapabilityProposal)
            .where(CapabilityProposal.session_id == chat.id)
            .where(col(CapabilityProposal.state).in_(OPEN_STATES))
        ).one()
        if open_count >= MAX_OPEN_PROPOSALS:
            return "limit"
        return None

    @staticmethod
    def _resolve_refusal(
        config: ServerConfig, resolved: ResolvedCapability | None
    ) -> str | None:
        if resolved is None:
            return "not_found"
        if resolved.entry.status != "ready" or not resolved.runnable_on("cloud"):
            return "not_runnable"
        if CapabilityProposalService._policy_forbids(config, resolved):
            return "not_allowed"
        return None

    @staticmethod
    def _runs_hooks_or_stdio(resolved: ResolvedCapability) -> tuple[bool, bool]:
        components = resolved.entry.components
        if components is None:
            return False, False
        hooks = bool(components.hooks is not None and components.hooks.events)
        stdio = any(m.transport == "stdio" for m in components.mcp_servers)
        return hooks, stdio

    @staticmethod
    def _policy_forbids(config: ServerConfig, resolved: ResolvedCapability) -> bool:
        hooks, stdio = CapabilityProposalService._runs_hooks_or_stdio(resolved)
        return (hooks and not config.addons_plugin_hooks) or (
            stdio and not config.addons_stdio_mcp
        )

    @staticmethod
    def _auto_skip_reason(
        db: Session,
        config: ServerConfig,
        chat: ChatSession,
        resolved: ResolvedCapability,
        proposal: CapabilityProposal,
    ) -> str | None:
        """The first auto-install guard (§6) that fails, or ``None`` when all hold."""
        item = CapabilityItem.model_validate(proposal.item)
        if config.addons_agent_proposals != "auto_allowed":
            return "policy"
        if item.source.trust not in AUTO_INSTALL_TRUSTS:
            return "trust"
        if item.kind not in ("plugin", "skill"):
            return "kind"
        if not CapabilityProposalService._trusted(
            db, proposal.user_id, proposal.agent_id, item.source.id
        ):
            return "trust_row"
        if any(CapabilityProposalService._runs_hooks_or_stdio(resolved)):
            return "components"
        if chat.mode != "building":
            return "mode"
        auto_count = db.exec(
            select(func.count())
            .select_from(CapabilityProposal)
            .where(CapabilityProposal.session_id == chat.id)
            .where(CapabilityProposal.auto == True)  # noqa: E712
        ).one()
        if auto_count >= MAX_AUTO_PER_SESSION:
            return "auto_limit"
        return None

    @staticmethod
    def _trusted(
        db: Session, user_id: uuid.UUID, agent_id: uuid.UUID, source_id: str
    ) -> bool:
        row = db.exec(
            select(CapabilitySourceTrust.id)
            .where(CapabilitySourceTrust.user_id == user_id)
            .where(CapabilitySourceTrust.source_id == source_id)
            .where(
                (CapabilitySourceTrust.agent_id == agent_id)
                | (
                    col(CapabilitySourceTrust.agent_id).is_(None)
                    # A desktop agent's row never trusts for a cloud agent.
                    & col(CapabilitySourceTrust.local_agent_id).is_(None)
                )
            )
        ).first()
        return row is not None

    @staticmethod
    def _streaming_message_id(db: Session, session_id: uuid.UUID) -> uuid.UUID | None:
        """The newest agent row still streaming: the message this tool call is in."""
        rows = db.exec(
            select(SessionMessage)
            .where(SessionMessage.session_id == session_id)
            .where(SessionMessage.role == "agent")
            .order_by(col(SessionMessage.sequence_number).desc())
            .limit(3)
        ).all()
        for row in rows:
            if (row.message_metadata or {}).get("streaming_in_progress") is True:
                return row.id
        return None

    # ── User routes ────────────────────────────────────────────────────

    @staticmethod
    def _owned(
        db: Session, user: User, proposal_id: uuid.UUID, *, lock: bool = False
    ) -> CapabilityProposal:
        statement = select(CapabilityProposal).where(CapabilityProposal.id == proposal_id)
        if lock:
            statement = statement.with_for_update().execution_options(
                populate_existing=True
            )
        proposal = db.exec(statement).first()
        if proposal is None or proposal.user_id != user.id:
            raise _http(404, "not_found", "Proposal not found.")
        return proposal

    @staticmethod
    def _require(proposal: CapabilityProposal, *states: str) -> None:
        if proposal.state not in states:
            raise _http(
                409,
                "invalid_transition",
                f"This proposal is {proposal.state}; that action is not available.",
            )

    @classmethod
    async def list_for_session(
        cls, db: Session, user: User, session_id: uuid.UUID
    ) -> CapabilityProposalsPublic:
        chat = db.get(ChatSession, session_id)
        if chat is None or chat.user_id != user.id:
            raise _http(404, "not_found", "Session not found.")
        proposals = list(
            db.exec(
                select(CapabilityProposal)
                .where(CapabilityProposal.session_id == session_id)
                .order_by(col(CapabilityProposal.created_at))
            ).all()
        )
        await cls._expire_stale(db, proposals)
        config = ServerConfigService.get_or_create(db)
        data = [cls.to_public(config, p) for p in proposals]
        return CapabilityProposalsPublic(data=data, count=len(data))

    @staticmethod
    def by_message(
        db: Session, message_ids: Iterable[uuid.UUID]
    ) -> dict[uuid.UUID, list[CapabilityProposal]]:
        """Proposals made in the given agent rows, oldest first (A2A history)."""
        ids = list(message_ids)
        if not ids:
            return {}
        grouped: dict[uuid.UUID, list[CapabilityProposal]] = {}
        for proposal in db.exec(
            select(CapabilityProposal)
            .where(col(CapabilityProposal.message_id).in_(ids))
            .order_by(col(CapabilityProposal.created_at))
        ).all():
            if proposal.message_id is not None:
                grouped.setdefault(proposal.message_id, []).append(proposal)
        return grouped

    @staticmethod
    def created_since(
        db: Session, session_id: uuid.UUID, since: datetime
    ) -> list[CapabilityProposal]:
        """The session's proposals created at or after ``since``, oldest first."""
        return list(
            db.exec(
                select(CapabilityProposal)
                .where(CapabilityProposal.session_id == session_id)
                .where(CapabilityProposal.created_at >= since)
                .order_by(col(CapabilityProposal.created_at))
            ).all()
        )

    @classmethod
    async def get(
        cls, db: Session, user: User, proposal_id: uuid.UUID
    ) -> CapabilityProposalPublic:
        proposal = cls._owned(db, user, proposal_id)
        await cls._expire_stale(db, [proposal])
        return cls.to_public(ServerConfigService.get_or_create(db), proposal)

    @classmethod
    async def install(
        cls,
        db: Session,
        user: User,
        proposal_id: uuid.UUID,
        remember_source: str | None,
    ) -> CapabilityProposalPublic:
        """``/install`` (E2 alias): the default action of a plugin, skill or
        mcp proposal; 422 ``action_not_available`` on any other kind."""
        proposal = cls._owned(db, user, proposal_id, lock=True)
        cls._require(proposal, "proposed")
        if proposal.kind not in DIRECTORY_KINDS:
            raise cls._action_not_available(action_of(proposal))
        return await cls._start_directory_install(db, user, proposal, remember_source)

    @classmethod
    async def act(
        cls,
        db: Session,
        user: User,
        proposal_id: uuid.UUID,
        action: str,
        remember_source: str | None,
    ) -> CapabilityProposalPublic:
        """Run the action the user chose on a ``proposed`` card (§4.2).

        ``action`` must be one of the proposal's ``actions``; ``open`` is
        client-only and always 422 ``action_not_available``.
        """
        proposal = cls._owned(db, user, proposal_id, lock=True)
        cls._require(proposal, "proposed")
        item = CapabilityItem.model_validate(proposal.item) if proposal.item else None
        if action == "open" or action not in offered_actions(proposal.kind, item):
            raise cls._action_not_available(action)
        if proposal.kind in DIRECTORY_KINDS:
            return await cls._start_directory_install(
                db, user, proposal, remember_source
            )
        if remember_source:
            raise _http(
                422,
                "source_not_trustable",
                "This source can't be marked to install without asking.",
            )
        if action == "use_in_chat":
            await cls._use_in_chat(db, user, proposal)
        else:
            # delegate, install_agent, agent connect: server work in the runner.
            proposal.action = action
            proposal.state = "installing"
            proposal.progress = cls._pending_steps(proposal.kind, action)
            proposal.error = None
            cls._save(db, proposal)
            await cls._emit(db, proposal)
            cls._schedule_install(proposal.id)
        return cls.to_public(ServerConfigService.get_or_create(db), proposal)

    @staticmethod
    def _action_not_available(action: str) -> HTTPException:
        return _http(
            422, "action_not_available", f"{action} is not available for this proposal."
        )

    @classmethod
    async def _use_in_chat(
        cls, db: Session, user: User, proposal: CapabilityProposal
    ) -> None:
        """Knowledge: no server work; the continuation names the article."""
        live = CapabilitySearchService.resolve(db, user, proposal.ref)
        if live is None:
            item = CapabilityItem.model_validate(proposal.item)
            raise _http(409, "not_found", f"{item.title} is no longer available.")
        proposal.action = "use_in_chat"
        proposal.outcome = {"article_id": live.ref.partition(":")[2]}
        await cls._transition(db, proposal, "ready")

    @classmethod
    async def _start_directory_install(
        cls,
        db: Session,
        user: User,
        proposal: CapabilityProposal,
        remember_source: str | None,
    ) -> CapabilityProposalPublic:
        """The v1 install of a locked ``proposed`` plugin, skill or mcp row."""
        config = ServerConfigService.get_or_create(db)
        item = CapabilityItem.model_validate(proposal.item)
        if remember_source and not cls.can_remember_source(config, item):
            raise _http(
                422,
                "source_not_trustable",
                "Addons from this source can't be installed without asking.",
            )
        found = CapabilitySearchService.find(db, user, proposal.ref)
        if found is not None and cls._policy_forbids(config, found):
            raise _http(
                409,
                "not_allowed",
                f"{item.title} can't be installed under the current server policy.",
            )
        live = CapabilitySearchService.resolve(db, user, proposal.ref, runs_on="cloud")
        if live is None:
            raise _http(409, "not_found", f"{item.title} is no longer available.")
        live_item = CapabilityItem.model_validate(
            live.model_dump(exclude={"installed_state", "actions"})
        )
        if live_item.digest != item.digest:
            proposal.item = live_item.model_dump(mode="json")
            cls._save(db, proposal)
            await cls._emit(db, proposal)
            raise _http(
                409,
                "item_changed",
                f"{live_item.title} changed since it was proposed. Check it again.",
            )
        if remember_source:
            cls._remember_source(db, proposal, live_item, scope=remember_source)
        proposal.action = action_of(proposal)
        proposal.state = "installing"
        proposal.progress = cls._pending_steps(proposal.kind, proposal.action)
        proposal.error = None
        cls._save(db, proposal)
        await cls._emit(db, proposal)
        cls._schedule_install(proposal.id)
        return cls.to_public(config, proposal)

    @classmethod
    async def dismiss(
        cls, db: Session, user: User, proposal_id: uuid.UUID
    ) -> CapabilityProposalPublic:
        proposal = cls._owned(db, user, proposal_id, lock=True)
        cls._require(proposal, "proposed")
        await cls._transition(db, proposal, "dismissed")
        return cls.to_public(ServerConfigService.get_or_create(db), proposal)

    @classmethod
    async def retry(
        cls, db: Session, user: User, proposal_id: uuid.UUID
    ) -> CapabilityProposalPublic:
        proposal = cls._owned(db, user, proposal_id, lock=True)
        cls._require(proposal, "failed")
        proposal.state = "installing"
        proposal.progress = cls._pending_steps(proposal.kind, action_of(proposal))
        proposal.error = None
        # The failure's message was for the failed state; the next final
        # state posts its own.
        proposal.continuation_message_id = None
        cls._save(db, proposal)
        await cls._emit(db, proposal)
        cls._schedule_install(proposal.id)
        return cls.to_public(ServerConfigService.get_or_create(db), proposal)

    @classmethod
    async def skip_signin(
        cls, db: Session, user: User, proposal_id: uuid.UUID
    ) -> CapabilityProposalPublic:
        proposal = cls._owned(db, user, proposal_id, lock=True)
        cls._require(proposal, "needs_signin")
        outcome = dict(proposal.outcome or {})
        outcome["signin_skipped"] = True
        outcome["credentials"] = cls._credential_statuses(proposal.signin or [])
        proposal.outcome = outcome
        await cls._transition(db, proposal, "ready")
        return cls.to_public(ServerConfigService.get_or_create(db), proposal)

    @classmethod
    async def refresh(
        cls, db: Session, user: User, proposal_id: uuid.UUID
    ) -> CapabilityProposalPublic:
        proposal = cls._owned(db, user, proposal_id, lock=True)
        cls._require(proposal, "needs_signin")
        agent = db.get(Agent, proposal.agent_id)
        if agent is None:
            raise _http(404, "not_found", "Proposal not found.")
        await cls._recheck_signin(db, proposal, agent=agent, owner=user)
        return cls.to_public(ServerConfigService.get_or_create(db), proposal)

    @classmethod
    async def undo(
        cls, db: Session, user: User, proposal_id: uuid.UUID
    ) -> CapabilityProposalPublic:
        proposal = cls._owned(db, user, proposal_id, lock=True)
        cls._require(proposal, "ready")
        link_id = (proposal.outcome or {}).get("link_id")
        if not proposal.auto or not link_id:
            raise _http(
                409, "invalid_transition", "Only an automatic install can be undone."
            )
        await AddonInstallService.uninstall(
            db,
            agent_id=proposal.agent_id,
            user_id=user.id,
            link_id=uuid.UUID(link_id),
        )
        # ``uninstall`` commits, which drops the row lock: a concurrent undo
        # may have finished meanwhile. Re-lock and transition only once.
        proposal = cls._owned(db, user, proposal_id, lock=True)
        if proposal.state != "ready":
            return cls.to_public(ServerConfigService.get_or_create(db), proposal)
        # ``undone`` follows the ``ready`` continuation and posts its own.
        proposal.continuation_message_id = None
        await cls._transition(db, proposal, "undone")
        return cls.to_public(ServerConfigService.get_or_create(db), proposal)

    # ── Trusted sources ────────────────────────────────────────────────

    @staticmethod
    def _remember_source(
        db: Session,
        proposal: CapabilityProposal,
        item: CapabilityItem,
        *,
        scope: str,
    ) -> None:
        """Upsert the trust row (a repeat is a no-op). Committed with the install."""
        agent_id = proposal.agent_id if scope == "agent" else None
        statement = (
            select(CapabilitySourceTrust)
            .where(CapabilitySourceTrust.user_id == proposal.user_id)
            .where(CapabilitySourceTrust.source_id == item.source.id)
        )
        statement = statement.where(
            CapabilitySourceTrust.agent_id == agent_id
            if agent_id is not None
            else col(CapabilitySourceTrust.agent_id).is_(None)
            & col(CapabilitySourceTrust.local_agent_id).is_(None)
        )
        if db.exec(statement).first() is not None:
            return
        db.add(
            CapabilitySourceTrust(
                user_id=proposal.user_id,
                agent_id=agent_id,
                source_id=item.source.id,
                source_name=item.source.name[:255],
            )
        )

    @staticmethod
    def _trust_public(
        trust: CapabilitySourceTrust, agent_name: str | None
    ) -> CapabilitySourceTrustPublic:
        if trust.local_agent_id is not None:
            scope = "local_agent"
        elif trust.agent_id is not None:
            scope = "agent"
        else:
            scope = "user"
        return CapabilitySourceTrustPublic(
            id=trust.id,
            scope=scope,
            agent_id=trust.agent_id,
            local_agent_id=(
                uuid.UUID(trust.local_agent_id) if trust.local_agent_id else None
            ),
            agent_name=agent_name if trust.agent_id is not None else None,
            source_id=trust.source_id,
            source_name=trust.source_name,
            created_at=trust.created_at,
        )

    @staticmethod
    def list_trusted_sources(
        db: Session,
        user: User,
        agent_id: uuid.UUID | None = None,
        *,
        local_agent_id: uuid.UUID | None = None,
        include_local_agents: bool = False,
    ) -> CapabilitySourceTrustsPublic:
        """``agent_id`` / ``local_agent_id``: that agent's rows plus the user
        rows. Otherwise every row, except ``local_agent`` rows unless
        ``include_local_agents`` (E8: older desktops don't know the scope)."""
        if agent_id is not None and local_agent_id is not None:
            raise _http(
                422, "invalid_input", "Give agent_id or local_agent_id, not both."
            )
        user_scope = col(CapabilitySourceTrust.agent_id).is_(None) & col(
            CapabilitySourceTrust.local_agent_id
        ).is_(None)
        statement = (
            select(CapabilitySourceTrust, Agent.name)
            .outerjoin(Agent, Agent.id == CapabilitySourceTrust.agent_id)
            .where(CapabilitySourceTrust.user_id == user.id)
            .order_by(col(CapabilitySourceTrust.created_at).desc())
        )
        if agent_id is not None:
            statement = statement.where(
                (CapabilitySourceTrust.agent_id == agent_id) | user_scope
            )
        elif local_agent_id is not None:
            statement = statement.where(
                (CapabilitySourceTrust.local_agent_id == str(local_agent_id))
                | user_scope
            )
        elif not include_local_agents:
            statement = statement.where(
                col(CapabilitySourceTrust.local_agent_id).is_(None)
            )
        data = [
            CapabilityProposalService._trust_public(trust, agent_name)
            for trust, agent_name in db.exec(statement).all()
        ]
        config = ServerConfigService.get_or_create(db)
        return CapabilitySourceTrustsPublic(
            data=data,
            count=len(data),
            policy=CapabilityPolicy(agent_proposals=config.addons_agent_proposals),
        )

    @staticmethod
    def create_trusted_source(
        db: Session, user: User, body: CapabilitySourceTrustCreate
    ) -> tuple[CapabilitySourceTrustPublic, bool]:
        """Add a trust row; returns ``(row, created)``. A repeat returns the row."""
        config = ServerConfigService.get_or_create(db)
        if config.addons_agent_proposals != "auto_allowed":
            raise _http(
                403, "not_allowed", "Automatic installs are not allowed on this server."
            )
        if body.scope == "local_agent":
            if body.local_agent_id is None or body.agent_id is not None:
                raise _http(
                    422,
                    "invalid_input",
                    "scope local_agent needs local_agent_id and no agent_id.",
                )
        elif body.local_agent_id is not None:
            raise _http(
                422,
                "invalid_input",
                "local_agent_id is allowed only with scope local_agent.",
            )
        agent: Agent | None = None
        if body.scope == "agent":
            agent = db.get(Agent, body.agent_id) if body.agent_id else None
            if agent is None or agent.owner_id != user.id:
                raise _http(404, "not_found", "Agent not found.")
        # The desktop agent's id is opaque: bound to the caller, not checked.
        local_agent_id = (
            str(body.local_agent_id) if body.scope == "local_agent" else None
        )
        source_name = next(
            (
                row.source_name
                for row in AddonDirectoryService.index_for(db, user)
                if row.source_id == body.source_id
                and body.source_id.startswith("marketplace:")
            ),
            None,
        )
        if source_name is None:
            raise _http(
                400,
                "source_not_trustable",
                "Only marketplaces you can see are trustable sources.",
            )
        agent_id = agent.id if agent is not None else None
        statement = (
            select(CapabilitySourceTrust)
            .where(CapabilitySourceTrust.user_id == user.id)
            .where(CapabilitySourceTrust.source_id == body.source_id)
        )
        if agent_id is not None:
            statement = statement.where(CapabilitySourceTrust.agent_id == agent_id)
        elif local_agent_id is not None:
            statement = statement.where(
                CapabilitySourceTrust.local_agent_id == local_agent_id
            )
        else:
            statement = statement.where(
                col(CapabilitySourceTrust.agent_id).is_(None)
                & col(CapabilitySourceTrust.local_agent_id).is_(None)
            )
        trust = db.exec(statement).first()
        created = trust is None
        if trust is None:
            trust = CapabilitySourceTrust(
                user_id=user.id,
                agent_id=agent_id,
                local_agent_id=local_agent_id,
                source_id=body.source_id,
                source_name=source_name[:255],
            )
            db.add(trust)
            db.commit()
            db.refresh(trust)
        return (
            CapabilityProposalService._trust_public(
                trust, agent.name if agent is not None else None
            ),
            created,
        )

    @staticmethod
    def delete_trusted_source(db: Session, user: User, trust_id: uuid.UUID) -> None:
        trust = db.get(CapabilitySourceTrust, trust_id)
        if trust is None or trust.user_id != user.id:
            raise _http(404, "not_found", "Trusted source not found.")
        db.delete(trust)
        db.commit()

    # ── Server-side hooks ──────────────────────────────────────────────

    @classmethod
    async def on_credential_connected(cls, db: Session, credential: Credential) -> None:
        """Re-check the owner's ``needs_signin`` proposals waiting on ``credential``."""
        wanted = str(credential.id)
        proposals = db.exec(
            select(CapabilityProposal)
            .where(CapabilityProposal.user_id == credential.owner_id)
            .where(CapabilityProposal.state == "needs_signin")
        ).all()
        owner = db.get(User, credential.owner_id)
        for proposal in proposals:
            if owner is None or not any(
                str(s.get("credential_id")) == wanted for s in proposal.signin or []
            ):
                continue
            # The OAuth callback races the user's Refresh: lock, then re-check.
            locked = db.exec(
                select(CapabilityProposal)
                .where(CapabilityProposal.id == proposal.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).first()
            agent = db.get(Agent, proposal.agent_id)
            if locked is None or locked.state != "needs_signin" or agent is None:
                db.rollback()
                continue
            await cls._recheck_signin(db, locked, agent=agent, owner=owner)

    @classmethod
    async def handle_stream_ended(cls, event_data: dict[str, Any]) -> None:
        """``STREAM_COMPLETED`` / ``ERROR`` / ``INTERRUPTED``: run waiting installs."""
        session_id = (event_data.get("meta") or {}).get("session_id")
        if not session_id:
            return
        try:
            session_uuid = uuid.UUID(str(session_id))
        except ValueError:
            return
        with create_session() as db:
            ids = db.exec(
                select(CapabilityProposal.id)
                .where(CapabilityProposal.session_id == session_uuid)
                .where(CapabilityProposal.state == "installing")
            ).all()
        for proposal_id in ids:
            cls._schedule_install(proposal_id, turn_ended=True)

    # ── Install runner ─────────────────────────────────────────────────

    @classmethod
    def _schedule_install(cls, proposal_id: uuid.UUID, *, turn_ended: bool = False) -> None:
        create_task_with_error_logging(
            cls.run_install(proposal_id, turn_ended=turn_ended),
            task_name=f"capability_install_{proposal_id}",
        )

    @classmethod
    async def run_install(cls, proposal_id: uuid.UUID, *, turn_ended: bool = False) -> None:
        """Install an ``installing`` proposal, unless its session is streaming.

        ``turn_ended``: called from a stream-end handler, which may run before
        the session's own handler clears ``interaction_status``.
        """
        # ``_running`` only tells ``_expire_stale`` this process is on it; who
        # may run is decided by the claim in ``_run_install``.
        cls._running.add(proposal_id)
        try:
            with create_session() as db:
                await cls._run_install(db, proposal_id, turn_ended=turn_ended)
        finally:
            cls._running.discard(proposal_id)

    @classmethod
    async def _run_install(
        cls, db: Session, proposal_id: uuid.UUID, *, turn_ended: bool
    ) -> None:
        proposal = cls._lock_installing(db, proposal_id, wait=turn_ended)
        if proposal is None:
            return
        chat = db.get(ChatSession, proposal.session_id)
        agent = db.get(Agent, proposal.agent_id)
        owner = db.get(User, proposal.user_id)
        if chat is None or agent is None or owner is None:
            return
        if not turn_ended and chat.interaction_status != "":
            await cls._step(db, proposal, "wait_turn", "running")
            db.refresh(chat)
            if chat.interaction_status != "":
                return  # a STREAM_* end handler picks it up
            # The turn may have ended while the wait was written: re-lock
            # rather than act on the earlier read.
            proposal = cls._lock_installing(db, proposal_id)
            if proposal is None:
                return
        if not cls._claim(db, proposal):
            return
        if any(s.get("step") == "wait_turn" for s in proposal.progress or []):
            await cls._step(db, proposal, "wait_turn", "done")

        try:
            runner = cls._runner_for(proposal.kind, action_of(proposal))
            if runner is None:
                raise _InstallFailure(
                    "action_not_available", "This action is not available."
                )
            await runner(db, proposal, agent=agent, owner=owner)
        except _InstallFailure as failure:
            db.rollback()
            db.refresh(proposal)
            await cls._fail(db, proposal, failure.code, failure.message)
        except Exception:
            logger.exception("Capability install %s failed", proposal_id)
            db.rollback()
            db.refresh(proposal)
            await cls._fail(
                db, proposal, "install_failed", "The install could not be completed."
            )

    @classmethod
    def _runner_for(cls, kind: str, action: str) -> Any:
        """The dispatcher (§4.3): the coroutine running ``(kind, action)``."""
        return {
            ("plugin", "install"): cls._install_addon,
            ("skill", "install"): cls._install_addon,
            ("mcp", "connect"): cls._install_mcp,
            ("agent", "connect"): cls._connect_agent,
            ("agent", "install_agent"): cls._install_catalog_agent,
            ("agent", "delegate"): cls._delegate,
        }.get((kind, action))

    @staticmethod
    def _lock_installing(
        db: Session, proposal_id: uuid.UUID, *, wait: bool = False
    ) -> CapabilityProposal | None:
        """The row, locked, when it is ``installing``; ``None`` if another holds it.

        ``wait`` blocks instead of skipping a locked row: the stream-end runner
        must not vanish while the waiting runner briefly holds the lock.
        """
        proposal = db.exec(
            select(CapabilityProposal)
            .where(CapabilityProposal.id == proposal_id)
            .with_for_update(skip_locked=not wait)
            .execution_options(populate_existing=True)
        ).first()
        if proposal is None or proposal.state != "installing":
            db.rollback()
            return None
        return proposal

    @classmethod
    def _claim(cls, db: Session, proposal: CapabilityProposal) -> bool:
        """Move the first real step ``pending`` -> ``running``; False if taken.

        Done under the row lock, so exactly one runner (in any worker) wins;
        a retry resets the steps to ``pending``.
        """
        progress = [dict(s) for s in proposal.progress or []]
        first = next((s for s in progress if s.get("step") != "wait_turn"), None)
        if first is None:
            db.rollback()
            return False
        if first.get("status") != "pending":
            db.rollback()
            return False
        first["status"] = "running"
        proposal.progress = progress
        cls._save(db, proposal)
        return True

    @classmethod
    async def _install_addon(
        cls, db: Session, proposal: CapabilityProposal, *, agent: Agent, owner: User
    ) -> None:
        from app.services.agents.addons_service import AddonsService

        item = CapabilityItem.model_validate(proposal.item)
        source, _, entry_id = proposal.ref.partition(":")
        await cls._step(db, proposal, "link", "running")
        existing = installed_addon_for(
            AddonsService.build(db, agent, owner), source, entry_id
        )
        if existing is not None and existing.link is not None:
            # A retry after the link step succeeded: sync what is there.
            link = db.get(AgentPluginLink, existing.link.id)
            if link is None:
                raise _InstallFailure("install_failed", "The installed link is gone.")
            result: Any = _ReusedInstall(link=link, provisioning=_NoChange())
        else:
            result = cls._create_link(db, source, entry_id, agent=agent, owner=owner)
        await cls._step(db, proposal, "link", "done")

        async def on_step(step: str, status: str, detail: str | None = None) -> None:
            await cls._step(db, proposal, step, status, detail)

        response = await AddonInstallService.finish_install(
            db,
            agent=agent,
            user_id=owner.id,
            result=result,
            message_prefix="Capability installed.",
            on_step=on_step,
        )
        # The sync names a plugin by its link's snapshot name (a catalog skill
        # included), which is what the install just wrote.
        own_name = result.link.snapshot_plugin_name or item.name
        # Only this item's own failure fails the proposal; another plugin
        # failing in the same sync is that plugin's problem.
        failed = next(
            (
                r
                for r in response.plugin_results
                if r.status == "failed" and r.plugin_name == own_name
            ),
            None,
        )
        if failed is not None:
            await cls._step(db, proposal, "env_sync", "failed")
            raise _InstallFailure(
                "env_sync_failed",
                failed.error_message or "The agent's environment could not load it.",
            )

        link = result.link
        db.refresh(link)
        proposal.outcome = {
            **{k: v for k, v in (proposal.outcome or {}).items() if k == "auto_skipped"},
            "link_id": str(link.id),
            "installed_version": link.installed_version or item.version,
            "new_skills": [a.name for a in item.adds if a.type == "skill"],
            "credentials": [],
            "signin_skipped": False,
        }
        await cls._recheck_signin(
            db, proposal, agent=agent, owner=owner, entering=True
        )

    @staticmethod
    def _create_link(
        db: Session, source: str, entry_id: str, *, agent: Agent, owner: User
    ) -> Any:
        from app.services.plugins.llm_plugin_service import LLMPluginService
        from app.services.skills.exceptions import SkillCatalogError
        from app.services.skills.skill_catalog_service import SkillCatalogService

        try:
            entry_uuid = uuid.UUID(entry_id)
        except ValueError:
            raise _InstallFailure("not_found", "This capability is no longer available.")
        if source == "core-marketplace":
            try:
                return LLMPluginService.install_plugin_for_agent(
                    session=db,
                    agent_id=agent.id,
                    data=AgentPluginLinkCreate(plugin_id=entry_uuid),
                )
            except ValueError as e:
                raise _InstallFailure("install_failed", str(e))
            except HTTPException as e:
                detail = e.detail if isinstance(e.detail, dict) else {}
                raise _InstallFailure(
                    str(detail.get("code") or "install_failed"),
                    str(detail.get("message") or e.detail),
                )
        if source == "core-catalog":
            try:
                package = SkillCatalogService.get_package(db, entry_uuid, owner)
                revision = SkillCatalogService.resolve_revision(db, package)
                return SkillCatalogService.install_into_agent(
                    db, agent=agent, package=package, revision=revision
                )
            except SkillCatalogError as e:
                raise _InstallFailure(e.code, e.message)
        raise _InstallFailure("not_found", "This capability is no longer available.")

    @classmethod
    async def _install_mcp(
        cls, db: Session, proposal: CapabilityProposal, *, agent: Agent, owner: User
    ) -> None:
        from app.models.mcp.mcp_provider import ConnectMcpProviderExternalRequest
        from app.services.mcp_providers.mcp_provider_service import (
            MCPProviderError,
            MCPProviderService,
        )

        item = CapabilityItem.model_validate(proposal.item)
        resolved = CapabilitySearchService.find(db, owner, proposal.ref)
        install = getattr(resolved.entry, "install", None) if resolved else None
        descriptor = getattr(install, "mcp", None)
        if descriptor is None or not descriptor.url:
            raise _InstallFailure("not_found", f"{item.title} is no longer available.")
        oauth = descriptor.auth == "oauth"
        await cls._step(db, proposal, "connect", "running")
        try:
            connection = await MCPProviderService.connect_to_external(
                db,
                owner,
                ConnectMcpProviderExternalRequest(
                    endpoint_url=descriptor.url,
                    transport="sse" if descriptor.transport == "sse" else "streamable-http",
                    auth_mode="oauth_dcr" if oauth else "none",
                    consumer_agent_id=agent.id,
                    label=item.title,
                ),
            )
        except MCPProviderError as e:
            await cls._step(db, proposal, "connect", "failed")
            raise _InstallFailure("connect_failed", e.message)
        await cls._step(db, proposal, "connect", "done")
        proposal.outcome = {
            "credential_id": str(connection.credential_id),
            "installed_version": item.version,
            "new_skills": [],
            "credentials": [],
            "signin_skipped": False,
        }
        if oauth:
            proposal.signin = [
                {
                    "slot": connection.endpoint_url,
                    "type": MCP_OAUTH_SIGNIN,
                    "credential_id": str(connection.credential_id),
                    "oauth_app": None,
                    "connected": False,
                }
            ]
            proposal.outcome["credentials"] = cls._credential_statuses(proposal.signin)
            proposal.state = "needs_signin"
            cls._save(db, proposal)
            await cls._emit(db, proposal)
        else:
            await cls._transition(db, proposal, "ready")

    # ── Agent actions ──────────────────────────────────────────────────

    @classmethod
    async def _connect_agent(
        cls, db: Session, proposal: CapabilityProposal, *, agent: Agent, owner: User
    ) -> None:
        """Connect another person's agent to this one as an MCP tool provider."""
        from app.models.mcp.mcp_connector import MCPConnector
        from app.models.mcp.mcp_provider import ConnectMcpProviderAgentRequest
        from app.services.mcp_providers.mcp_provider_service import (
            MCPProviderError,
            MCPProviderService,
        )

        item = CapabilityItem.model_validate(proposal.item)
        connector_id = item.agent.connector_id if item.agent else None
        if connector_id is None:
            raise _InstallFailure("not_found", f"{item.title} is no longer available.")
        await cls._step(db, proposal, "connect", "running")
        try:
            connection = await MCPProviderService.connect_to_agent(
                db,
                owner,
                ConnectMcpProviderAgentRequest(
                    connector_id=connector_id,
                    consumer_agent_id=agent.id,
                    label=item.title,
                ),
            )
        except MCPProviderError as e:
            await cls._step(db, proposal, "connect", "failed")
            raise _InstallFailure("connect_failed", e.message)
        # The provider is the connected (producer) agent, never this one.
        connector = db.get(MCPConnector, connector_id)
        provider = db.get(Agent, connector.agent_id) if connector else None
        await cls._step(db, proposal, "connect", "done")
        proposal.outcome = {
            "credential_id": str(connection.credential_id),
            "provider_agent_id": str(provider.id) if provider else None,
            "provider_agent_name": provider.name if provider else item.title,
        }
        await cls._transition(db, proposal, "ready")

    @classmethod
    async def _install_catalog_agent(
        cls, db: Session, proposal: CapabilityProposal, *, agent: Agent, owner: User
    ) -> None:
        """Install a catalog bundle as a new, separate agent of the owner."""
        from app.services.bundles.bundle_service import BundleService
        from app.services.bundles.catalog_service import CatalogService
        from app.services.bundles.install_service import InstallError, InstallService

        item = CapabilityItem.model_validate(proposal.item)
        bundle_id = item.agent.bundle_id if item.agent else None
        await cls._step(db, proposal, "create_agent", "running")
        bundle = BundleService.get_bundle_by_id(db, bundle_id) if bundle_id else None
        if bundle is None or not CatalogService.user_can_install(db, bundle, owner):
            raise _InstallFailure("not_found", f"{item.title} is no longer available.")
        try:
            # Idempotent: an existing consumer install is returned.
            installed = await InstallService.install_bundle(
                session=db, user=owner, bundle=bundle, request=None
            )
        except InstallError as e:
            raise _InstallFailure("install_failed", str(e))
        await cls._step(db, proposal, "create_agent", "done")
        proposal.outcome = {
            "agent_id": str(installed.id),
            "agent_name": installed.name,
        }
        await cls._transition(db, proposal, "ready")

    @classmethod
    async def _delegate(
        cls, db: Session, proposal: CapabilityProposal, *, agent: Agent, owner: User
    ) -> None:
        """Hand the agent's brief to one of the owner's agents as a task.

        Mirrors the non-parent branch of ``TaskProtocolService._create_task``
        and its caps. ``external_ref`` keys the task to the proposal, so a
        retry finds the task instead of creating a second one. The result
        comes back through ``deliver_feedback_to_source``.
        """
        from app.models.tasks.input_task import (
            AgentTaskCreate,
            InputTask,
            InputTaskStatus,
        )
        from app.services.tasks.input_task_service import (
            InputTaskError,
            InputTaskService,
        )
        from app.services.tasks.task_protocol_service import (
            MAX_CHAIN_DEPTH,
            MAX_TASKS_PER_SESSION,
        )

        item = CapabilityItem.model_validate(proposal.item)
        target_id = item.agent.agent_id if item.agent else None
        target = db.get(Agent, target_id) if target_id else None
        if (
            target is None
            or target.owner_id != owner.id
            or not target.is_active
            or target.id == proposal.agent_id
        ):
            raise _InstallFailure("not_found", f"{item.title} is no longer available.")
        brief = (proposal.brief or "").strip()
        if not brief:
            raise _InstallFailure("invalid_input", "The brief for this task is missing.")
        await cls._step(db, proposal, "handover", "running")
        external_ref = f"capability:{proposal.id}"
        task = db.exec(
            select(InputTask)
            .where(InputTask.owner_id == owner.id)
            .where(InputTask.external_ref == external_ref)
        ).first()
        if task is None:
            created_here = db.exec(
                select(func.count())
                .select_from(InputTask)
                .where(InputTask.source_session_id == proposal.session_id)
            ).one()
            if created_here >= MAX_TASKS_PER_SESSION:
                raise _InstallFailure(
                    "task_limit",
                    f"This conversation has created {created_here} tasks; the "
                    f"limit is {MAX_TASKS_PER_SESSION}",
                )
            chat = db.get(ChatSession, proposal.session_id)
            current = (
                db.get(InputTask, chat.source_task_id)
                if chat is not None and chat.source_task_id
                else None
            )
            if current is not None and current.owner_id != owner.id:
                current = None
            depth = (
                InputTaskService.chain_depth(db, current) if current is not None else 0
            ) + 1
            if depth > MAX_CHAIN_DEPTH:
                raise _InstallFailure(
                    "chain_limit",
                    f"This would be depth {depth} in a task chain; the limit is "
                    f"{MAX_CHAIN_DEPTH}",
                )
            try:
                task, _name, created = await InputTaskService.create_task_from_agent(
                    db_session=db,
                    user_id=owner.id,
                    sender_agent_id=agent.id,
                    with_created=True,
                    data=AgentTaskCreate(
                        title=brief.splitlines()[0].strip()[:120],
                        description=brief,
                        priority="normal",
                        source_session_id=proposal.session_id,
                        assigned_agent_id=target.id,
                        assigned_node_id=None,
                        external_ref=external_ref,
                        own_queue=False,
                    ),
                )
            except InputTaskError as e:
                raise _InstallFailure("handover_failed", e.message)
            if created and task.chain_depth is None and not task.delegation_metadata:
                task.chain_depth = depth
                db.add(task)
                db.commit()
                db.refresh(task)
        elif task.session_id is None and task.status == InputTaskStatus.NEW:
            # A retry after create_task_from_agent committed the task but its
            # turn never started: start it now instead of reporting success.
            success, _session, error = await InputTaskService.execute_task(
                db_session=db,
                task=task,
                user_id=owner.id,
                acting_user_id=run_gate.agent_stamp(db, proposal.session_id, target),
            )
            if not success:
                raise _InstallFailure(
                    "handover_failed", error or "Failed to start the task."
                )
        await cls._step(db, proposal, "handover", "done")
        proposal.outcome = {
            "task_id": str(task.id),
            "task_ref": task.short_code or str(task.id),
            "agent_id": str(target.id),
            "agent_name": target.name,
        }
        await cls._transition(db, proposal, "ready")

    # ── Sign-in ────────────────────────────────────────────────────────

    @classmethod
    async def _recheck_signin(
        cls,
        db: Session,
        proposal: CapabilityProposal,
        *,
        agent: Agent,
        owner: User,
        entering: bool = False,
    ) -> None:
        """Recompute ``signin``; ``ready`` when nothing is left to sign in to.

        ``entering``: called at the end of an install (state ``installing``),
        which goes to ``needs_signin`` when something is left.
        """
        if proposal.kind == "mcp":
            signin = cls._mcp_signin(db, proposal, owner)
        else:
            signin = cls._addon_signin(db, proposal, agent=agent, owner=owner)
        proposal.signin = signin
        outcome = dict(proposal.outcome or {})
        outcome["credentials"] = cls._credential_statuses(signin)
        proposal.outcome = outcome
        if all(s["connected"] for s in signin):
            await cls._transition(db, proposal, "ready")
            return
        if entering:
            proposal.state = "needs_signin"
        cls._save(db, proposal)
        await cls._emit(db, proposal)

    @staticmethod
    def _addon_signin(
        db: Session, proposal: CapabilityProposal, *, agent: Agent, owner: User
    ) -> list[dict[str, Any]]:
        from app.services.agents.addons_service import AddonsService

        source, _, entry_id = proposal.ref.partition(":")
        addon = installed_addon_for(
            AddonsService.build(db, agent, owner), source, entry_id
        )
        issues = list(addon.credential_issues) if addon is not None else []
        if addon is not None and addon.link is not None:
            outcome = dict(proposal.outcome or {})
            outcome.setdefault("link_id", str(addon.link.id))
            proposal.outcome = outcome
        item = CapabilityItem.model_validate(proposal.item) if proposal.item else None
        open_slots = {issue.slot for issue in issues}
        signin: list[dict[str, Any]] = [
            {
                "slot": issue.slot,
                "type": issue.type,
                "credential_id": str(issue.credential_id) if issue.credential_id else None,
                "oauth_app": issue.oauth_app.model_dump(mode="json")
                if issue.oauth_app
                else None,
                "connected": False,
            }
            for issue in issues
        ]
        for credential in item.requires.credentials if item else []:
            if credential.slot in open_slots:
                continue
            signin.append(
                {
                    "slot": credential.slot,
                    "type": credential.type,
                    "credential_id": None,
                    "oauth_app": credential.oauth_app.model_dump(mode="json")
                    if credential.oauth_app
                    else None,
                    "connected": True,
                }
            )
        return signin

    @staticmethod
    def _mcp_signin(
        db: Session, proposal: CapabilityProposal, owner: User
    ) -> list[dict[str, Any]]:
        from app.services.mcp_providers.mcp_provider_service import (
            MCPProviderError,
            MCPProviderService,
        )

        signin = [dict(s) for s in proposal.signin or []]
        for entry in signin:
            credential_id = entry.get("credential_id")
            if not credential_id:
                continue
            try:
                status = MCPProviderService.get_status(
                    db, uuid.UUID(str(credential_id)), owner
                ).status
            except MCPProviderError:
                continue
            entry["connected"] = status == "connected"
        return signin

    @staticmethod
    def _credential_statuses(signin: Iterable[dict[str, Any]]) -> list[dict[str, str]]:
        return [
            {"slot": s["slot"], "status": "connected" if s.get("connected") else "not_connected"}
            for s in signin
        ]

    # ── State, progress, events ────────────────────────────────────────

    @staticmethod
    def _pending_steps(kind: str, action: str) -> list[dict[str, Any]]:
        if kind == "mcp":
            steps = MCP_STEPS
        elif kind == "agent":
            steps = {
                "connect": AGENT_CONNECT_STEPS,
                "install_agent": INSTALL_AGENT_STEPS,
                "delegate": DELEGATE_STEPS,
            }.get(action, ())
        else:
            steps = ADDON_STEPS
        return [{"step": step, "status": "pending"} for step in steps]

    @staticmethod
    def _save(db: Session, proposal: CapabilityProposal) -> None:
        proposal.updated_at = _now()
        db.add(proposal)
        db.commit()
        db.refresh(proposal)

    @classmethod
    async def _step(
        cls,
        db: Session,
        proposal: CapabilityProposal,
        step: str,
        status: str,
        detail: str | None = None,
    ) -> None:
        entry: dict[str, Any] = {"step": step, "status": status}
        if detail:
            entry["detail"] = detail
        progress = [dict(s) for s in proposal.progress or []]
        for index, existing in enumerate(progress):
            if existing.get("step") == step:
                progress[index] = entry
                break
        else:
            if step == "wait_turn":
                progress.insert(0, entry)
            else:
                progress.append(entry)
        proposal.progress = progress
        cls._save(db, proposal)
        await cls._emit(db, proposal)

    @classmethod
    async def _fail(
        cls, db: Session, proposal: CapabilityProposal, code: str, message: str
    ) -> None:
        if proposal.state != "installing":
            return
        progress = [dict(s) for s in proposal.progress or []]
        for step in progress:
            if step.get("status") == "running":
                step["status"] = "failed"
        proposal.progress = progress
        proposal.error = {"code": code, "message": message}
        await cls._transition(db, proposal, "failed")

    @classmethod
    async def _expire_stale(
        cls, db: Session, proposals: list[CapabilityProposal]
    ) -> None:
        """An install with no update for 15 minutes was interrupted (restart).

        A proposal still waiting for a turn that is still streaming is not
        stale: it is waiting for exactly what it says.
        """
        cutoff = _now() - STALE_INSTALL_AFTER
        for proposal in proposals:
            if (
                proposal.state != "installing"
                or proposal.id in cls._running
                or _aware(proposal.updated_at) > cutoff
            ):
                continue
            waiting = any(
                s.get("step") == "wait_turn" and s.get("status") == "running"
                for s in proposal.progress or []
            )
            if waiting:
                chat = db.get(ChatSession, proposal.session_id)
                if chat is not None and chat.interaction_status != "":
                    continue
            await cls._fail(db, proposal, "interrupted", "The action was interrupted.")

    @classmethod
    async def _transition(
        cls, db: Session, proposal: CapabilityProposal, state: str
    ) -> None:
        """Set ``state``, post the continuation for a final state, commit, emit."""
        if proposal.state == state:
            return
        proposal.state = state
        start_stream = False
        if state in CONTINUATION_STATES and proposal.continuation_message_id is None:
            cls._post_continuation(db, proposal)
            # Always ask for a stream: while one runs, initiate_stream queues
            # process_pending_messages behind the per-session lock.
            start_stream = True
        cls._save(db, proposal)
        await cls._emit(db, proposal)
        if start_stream:
            from app.services.sessions.session_service import SessionService

            create_task_with_error_logging(
                SessionService.initiate_stream(
                    session_id=proposal.session_id,
                    get_fresh_db_session=create_session,
                ),
                task_name=f"capability_continuation_{proposal.session_id}",
            )

    @staticmethod
    def _post_continuation(db: Session, proposal: CapabilityProposal) -> None:
        """Add the ``[Cinna]`` user message (uncommitted).

        The caller commits it together with ``continuation_message_id``, so a
        crash between the two cannot post twice.
        """
        from app.services.sessions.message_service import MessageService

        chat = db.get(ChatSession, proposal.session_id)
        if chat is None:
            return
        item = CapabilityItem.model_validate(proposal.item) if proposal.item else None
        title = item.title if item else "the capability"
        message = MessageService.create_message(
            session=db,
            session_id=proposal.session_id,
            role="user",
            content=CONTINUATION_PREFIX
            + CapabilityProposalService.continuation_text(proposal, item),
            message_metadata={
                "system_notice": {
                    "kind": "capability_proposal",
                    "proposal_id": str(proposal.id),
                    "state": proposal.state,
                    "action": proposal.action,
                    "title": title,
                    "item_kind": item.kind if item else None,
                }
            },
            sent_to_agent_status="pending",
            acting_user_id=CapabilityProposalService._continuation_stamp(db, chat),
            commit=False,
        )
        proposal.continuation_message_id = message.id

    @staticmethod
    def _continuation_stamp(db: Session, chat: ChatSession) -> uuid.UUID | None:
        """The owner's id if the conversation's last user message was theirs.

        The continuation carries on that message's turn, so it counts as the
        same person's (see ``run_gate``).
        """
        agent = db.get(Agent, chat.agent_id) if chat.agent_id else None
        last = db.exec(
            select(SessionMessage)
            .where(SessionMessage.session_id == chat.id, SessionMessage.role == "user")
            .order_by(col(SessionMessage.sequence_number).desc())
            .limit(1)
        ).first()
        if last is None or not run_gate.is_owner_batch([last], agent):
            return None
        return last.acting_user_id

    @staticmethod
    def continuation_text(
        proposal: CapabilityProposal, item: CapabilityItem | None
    ) -> str:
        """The sentence the agent reads (§5).

        Built from the item and the outcome, never from ``reason`` or ``brief``.
        """
        title = item.title if item else "the capability"
        outcome = proposal.outcome or {}
        action = action_of(proposal)
        if proposal.state == "dismissed":
            if proposal.kind == "knowledge":
                return (
                    f'The user dismissed the knowledge article "{title}". '
                    "Do not use it unless they ask."
                )
            if _agent_sub_kind(item) == "own_agent":
                return (
                    f"The user declined handing this work to {title}. "
                    "Continue it yourself or ask the user."
                )
            return (
                f"The user dismissed {title}. Do not set it up by hand without "
                "asking the user first."
            )
        if proposal.state == "failed":
            message = (proposal.error or {}).get("message") or "unknown error"
            if proposal.kind == "agent":
                verb = {
                    "delegate": f"Delegating to {title}",
                    "install_agent": f"Installing {title} as a new agent",
                    "connect": f"Connecting {title}",
                }.get(action, f"Installing {title}")
                return f"{verb} failed: {message.rstrip('.')}."
            return f"Installing {title} failed: {message.rstrip('.')}."
        if proposal.state == "undone":
            return f"The user removed {title}, which had been installed automatically."
        ready = CapabilityProposalService._ready_text(proposal, item, title, action)
        if ready is not None:
            return ready
        version = outcome.get("installed_version") or (item.version if item else None)
        head = f"The user installed {title}"
        if version:
            head += f" {version}"
        head += f" ({proposal.kind})."
        parts = [head]
        skipped = bool(outcome.get("signin_skipped"))
        credentials = [
            f"{c['slot']} connected"
            if c.get("status") == "connected"
            else f"{c['slot']} not connected" + (" (sign-in skipped)" if skipped else "")
            for c in outcome.get("credentials") or []
        ]
        if credentials:
            parts.append("Credentials: " + "; ".join(credentials) + ".")
        skills = [s for s in outcome.get("new_skills") or [] if isinstance(s, str)]
        if skills:
            parts.append("New skills: " + ", ".join(skills) + ".")
        parts.append("Continue the task.")
        return " ".join(parts)

    @staticmethod
    def _ready_text(
        proposal: CapabilityProposal,
        item: CapabilityItem | None,
        title: str,
        action: str,
    ) -> str | None:
        """The ``ready`` text of a knowledge or agent action; ``None`` for v1."""
        outcome = proposal.outcome or {}
        if proposal.kind == "knowledge" and action == "use_in_chat":
            source = item.source.name if item else "unknown"
            article_id = outcome.get("article_id") or ""
            return (
                f'The user wants you to use the knowledge article "{title}" '
                f"(source {source}) in this chat. Read it with the knowledge tool: "
                f'query_integration_knowledge with article_ids ["{article_id}"], '
                "then continue the task."
            )
        if proposal.kind != "agent":
            return None
        if action == "delegate":
            return (
                f"The user delegated the work in your brief to "
                f"{outcome.get('agent_name') or title} as task "
                f"{outcome.get('task_ref') or outcome.get('task_id')}. End your turn; "
                "the result arrives later as a message in this conversation."
            )
        if action == "install_agent":
            return (
                f"The user installed {title} as a new agent "
                f"({outcome.get('agent_name') or title}). It is a separate agent "
                "with its own chats and is not connected to you. To hand it work, "
                "search for it and propose it for delegation. Continue the task."
            )
        if action == "connect":
            return (
                f"The user connected {outcome.get('provider_agent_name') or title} "
                "to you as a tool provider. Its tools are available from your next "
                "turn. Continue the task."
            )
        return None

    @classmethod
    async def _emit(cls, db: Session, proposal: CapabilityProposal) -> None:
        public = cls.to_public(ServerConfigService.get_or_create(db), proposal)
        try:
            await event_service.emit_event(
                event_type=EventType.CAPABILITY_PROPOSAL_UPDATED,
                model_id=proposal.id,
                user_id=proposal.user_id,
                meta={"proposal": public.model_dump(mode="json")},
            )
        except Exception:
            logger.exception("Could not emit capability_proposal_updated %s", proposal.id)
