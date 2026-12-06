"""Capability discovery: search rows, agent proposals and auto-install trust.

Three groups live here:

- the **search row** (``CapabilityRow``) that ``GET /capabilities/search`` and
  the agent's ``capabilities_search`` tool return. It is a frozen contract
  shared with Cinna Desktop (plan §10.1): renaming, retyping or adding a field
  is a contract change;
- the ``capability_proposal`` table: one row per ``capabilities_propose`` call,
  refusals included, carrying a trusted snapshot of the item and the install
  state machine (§3);
- the ``capability_source_trust`` table: "always install from this source"
  rows a user saves from a proposal card (§6).
"""
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import JSON, CheckConstraint, Column, Index, text
from sqlmodel import Field, SQLModel

from app.models.addons.directory import DirectoryPublisher
from app.models.credentials.oauth_app import OAuthAppRef

CapabilityKind = Literal["plugin", "skill", "mcp", "knowledge", "agent"]
CapabilitySourceType = Literal[
    "marketplace",
    "catalog",
    "mcp_directory",
    "knowledge_source",
    "agent_catalog",
    "agent_connector",
    "own_agents",
]
CapabilityTrust = Literal["admin", "catalog", "public", "own"]
CapabilityInstalledState = Literal["not_installed", "installed", "installed_needs_setup"]
CapabilityAction = Literal[
    "install",
    "connect",
    "finish_setup",
    "open",
    "use_in_chat",
    "delegate",
    "install_agent",
]
CapabilityAgentSubKind = Literal["catalog_agent", "discoverable_agent", "own_agent"]
CapabilityMcpTransport = Literal["stdio", "http", "sse"]
CapabilityTrustScope = Literal["agent", "user", "local_agent"]
TRUST_SCOPES: tuple[str, ...] = ("agent", "user", "local_agent")
CapabilityAddType = Literal["skill", "command", "agent", "mcp_server", "hooks"]
CapabilityRunsOn = Literal["cloud", "desktop"]
AgentProposalsPolicy = Literal["off", "propose", "auto_allowed"]
AGENT_PROPOSALS_VALUES: tuple[str, ...] = ("off", "propose", "auto_allowed")

ProposalState = Literal[
    "refused",
    "proposed",
    "installing",
    "needs_signin",
    "ready",
    "dismissed",
    "failed",
    "undone",
]
RefusalCode = Literal[
    "not_found",
    "not_allowed",
    "not_runnable",
    "already_installed",
    "conversation_mode",
    "limit",
    "disabled",
]


# ── Search row (§10.1) ──────────────────────────────────────────────────


class CapabilitySource(SQLModel):
    type: CapabilitySourceType
    #: ``marketplace:<uuid>`` | ``core-catalog`` | ``core-mcp-directory`` |
    #: ``knowledge-source:<uuid>`` | ``core-own-agents`` |
    #: ``core-agent-connectors`` | ``core-agent-catalog``.
    id: str
    name: str
    trust: CapabilityTrust


class CapabilityAdd(SQLModel):
    type: CapabilityAddType
    name: str
    #: ``mcp_server`` adds only; ``None`` when unknown (older snapshots).
    transport: CapabilityMcpTransport | None = None


class CapabilityCredential(SQLModel):
    slot: str
    type: str
    description: str | None = None
    oauth_app: OAuthAppRef | None = None


class CapabilityRequires(SQLModel):
    credentials: list[CapabilityCredential] = Field(default_factory=list)


class CapabilityAgentInfo(SQLModel):
    """What an ``agent`` row points at; one id is set per ``sub_kind``."""

    sub_kind: CapabilityAgentSubKind
    agent_id: uuid.UUID | None = None
    bundle_id: str | None = None
    connector_id: uuid.UUID | None = None


class CapabilityItem(SQLModel):
    """A search row without the per-agent fields: the proposal's snapshot."""

    #: ``<directory source>:<id>``, e.g. ``core-marketplace:<plugin uuid>``;
    #: ``knowledge:<article uuid>``; ``agent:<uuid>`` |
    #: ``agent-connector:<connector uuid>`` | ``catalog-agent:<bundle_id>``.
    ref: str
    kind: CapabilityKind
    name: str
    title: str
    summary: str | None = None
    publisher: DirectoryPublisher
    source: CapabilitySource
    version: str | None = None
    digest: str | None = None
    adds: list[CapabilityAdd] = Field(default_factory=list)
    requires: CapabilityRequires = Field(default_factory=CapabilityRequires)
    runs_code: bool = False
    #: Set on ``agent`` rows only.
    agent: CapabilityAgentInfo | None = None
    #: Absolute web URL (``FRONTEND_HOST``); knowledge and agent rows only.
    web_url: str | None = None


class CapabilityRow(CapabilityItem):
    #: ``null`` when the caller named no agent.
    installed_state: CapabilityInstalledState | None = None
    actions: list[CapabilityAction] = Field(default_factory=list)


class CapabilityPolicy(SQLModel):
    agent_proposals: AgentProposalsPolicy = "auto_allowed"


#: Search warnings; today only ``knowledge_unavailable``.
KNOWLEDGE_UNAVAILABLE = "knowledge_unavailable"


class CapabilitySearchPublic(SQLModel):
    data: list[CapabilityRow]
    count: int
    policy: CapabilityPolicy
    warnings: list[str] = Field(default_factory=list)


class CliCapabilitySearchRequest(SQLModel):
    """``POST /cli/agents/{agent_id}/capabilities/search``."""

    q: str = Field(min_length=1, max_length=200)
    kinds: list[CapabilityKind] | None = None
    limit: int = Field(default=10, ge=1, le=50)


# ── Agent tool bodies (§10.2, §10.3) ───────────────────────────────────


class AgentCapabilitySearchRequest(SQLModel):
    session_id: uuid.UUID
    q: str = Field(min_length=1, max_length=200)
    kinds: list[CapabilityKind] | None = None
    limit: int = Field(default=10, ge=1, le=50)


class AgentCapabilitySearchResult(SQLModel):
    data: list[CapabilityRow]
    count: int
    warnings: list[str] = Field(default_factory=list)


class AgentCapabilityProposeRequest(SQLModel):
    session_id: uuid.UUID
    ref: str = Field(min_length=1, max_length=160)
    reason: str = Field(min_length=1, max_length=300)
    #: The task brief for an ``own_agent`` (delegate) row.
    brief: str | None = Field(default=None, min_length=1, max_length=1000)


class CapabilityRefusal(SQLModel):
    code: RefusalCode
    message: str


class AgentCapabilityProposeResult(SQLModel):
    """``status``: ``proposed`` | ``auto_installing`` | ``refused``.

    Serialised with ``exclude_none``: ``title``/``version`` ride on the first
    two, ``refusal`` on the last.
    """

    status: Literal["proposed", "auto_installing", "refused"]
    proposal_id: uuid.UUID
    title: str | None = None
    version: str | None = None
    refusal: CapabilityRefusal | None = None


class AgentCapabilityToolErrorBody(SQLModel):
    code: Literal["invalid_input", "invalid_session"]
    message: str


class AgentCapabilityToolError(SQLModel):
    error: AgentCapabilityToolErrorBody


# ── Proposals (§3) ─────────────────────────────────────────────────────


class CapabilityProposal(SQLModel, table=True):
    __tablename__ = "capability_proposal"
    __table_args__ = (
        Index("ix_capability_proposal_session_created", "session_id", "created_at"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    #: Indexed by ``ix_capability_proposal_session_created``.
    session_id: uuid.UUID = Field(foreign_key="session.id", ondelete="CASCADE")
    #: The agent message that was streaming when the tool ran (card matching).
    message_id: uuid.UUID | None = Field(
        default=None, foreign_key="message.id", ondelete="SET NULL"
    )
    agent_id: uuid.UUID = Field(foreign_key="agent.id", ondelete="CASCADE", index=True)
    #: The session owner.
    user_id: uuid.UUID = Field(foreign_key="user.id", ondelete="CASCADE", index=True)
    ref: str = Field(max_length=160)
    kind: str = Field(max_length=16)
    #: ``source.id`` of the item; ``None`` on a ``not_found`` refusal.
    source_id: str | None = Field(default=None, max_length=80)
    #: ``CapabilityItem`` as resolved by the server; ``None`` on ``not_found``.
    item: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    #: The agent's text. Display-only, never interpreted.
    reason: str = Field(max_length=300)
    #: The action the user chose (``install`` on an automatic install).
    action: str | None = Field(default=None, max_length=20)
    #: The agent's task brief; stored for ``own_agent`` rows only.
    brief: str | None = Field(default=None, max_length=1000)
    state: str = Field(max_length=20, index=True)
    auto: bool = Field(default=False)
    refusal_code: str | None = Field(default=None, max_length=32)
    #: ``[{step, status, detail?}]``.
    progress: list[dict[str, Any]] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False, server_default="[]")
    )
    #: Sign-in rows of a ``needs_signin`` proposal, kept from the last check:
    #: ``[{slot, type, credential_id, oauth_app, connected}]``.
    signin: list[dict[str, Any]] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False, server_default="[]")
    )
    outcome: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    #: ``{code, message}``.
    error: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    #: The ``[Cinna]`` message posted for the current final state; set in the
    #: same commit as the message, so a repeat never posts twice.
    continuation_message_id: uuid.UUID | None = Field(default=None)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class CapabilityProgressStep(SQLModel):
    step: str
    status: Literal["pending", "running", "done", "failed"]
    detail: str | None = None


class CapabilitySignin(SQLModel):
    slot: str
    #: A credential type (``oauth2_app`` …), or ``mcp_oauth`` for an MCP
    #: server connected with OAuth (sign in via
    #: ``GET /mcp-providers/{credential_id}/oauth/authorize``).
    type: str
    credential_id: uuid.UUID | None = None
    oauth_app: OAuthAppRef | None = None
    connected: bool = False


class CapabilityProposalError(SQLModel):
    code: str
    message: str


class CapabilityProposalPublic(SQLModel):
    id: uuid.UUID
    session_id: uuid.UUID
    message_id: uuid.UUID | None = None
    agent_id: uuid.UUID
    ref: str
    kind: str
    state: ProposalState
    auto: bool
    item: CapabilityItem | None = None
    reason: str
    action: str | None = None
    brief: str | None = None
    #: The actions the card may offer in the current state.
    actions: list[CapabilityAction] = Field(default_factory=list)
    refusal: CapabilityRefusal | None = None
    progress: list[CapabilityProgressStep] = Field(default_factory=list)
    signin: list[CapabilitySignin] = Field(default_factory=list)
    outcome: dict[str, Any] | None = None
    error: CapabilityProposalError | None = None
    can_undo: bool = False
    can_remember_source: bool = False
    created_at: datetime
    updated_at: datetime


class CapabilityProposalsPublic(SQLModel):
    data: list[CapabilityProposalPublic]
    count: int


class CapabilityInstallRequest(SQLModel):
    remember_source: Literal["agent", "user"] | None = None


class CapabilityActRequest(SQLModel):
    action: CapabilityAction
    remember_source: Literal["agent", "user"] | None = None


# ── Knowledge article (user route) ─────────────────────────────────────


class CapabilityKnowledgeArticleSource(SQLModel):
    id: uuid.UUID
    name: str


class CapabilityKnowledgeArticlePublic(SQLModel):
    """``GET /capabilities/knowledge-articles/{id}``: the full article, uncapped."""

    id: uuid.UUID
    title: str
    description: str
    content: str
    file_path: str
    tags: list[str] = Field(default_factory=list)
    source: CapabilityKnowledgeArticleSource
    web_url: str


# ── Auto-install trust (§6) ────────────────────────────────────────────


class CapabilitySourceTrust(SQLModel, table=True):
    __tablename__ = "capability_source_trust"
    __table_args__ = (
        Index(
            "uq_capability_source_trust_agent",
            "user_id",
            "agent_id",
            "source_id",
            unique=True,
            postgresql_where=text("agent_id IS NOT NULL"),
        ),
        Index(
            "uq_capability_source_trust_user",
            "user_id",
            "source_id",
            unique=True,
            postgresql_where=text("agent_id IS NULL AND local_agent_id IS NULL"),
        ),
        Index(
            "uq_capability_source_trust_local_agent",
            "user_id",
            "local_agent_id",
            "source_id",
            unique=True,
            postgresql_where=text("local_agent_id IS NOT NULL"),
        ),
        CheckConstraint(
            "NOT (agent_id IS NOT NULL AND local_agent_id IS NOT NULL)",
            name="ck_capability_source_trust_one_scope",
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    user_id: uuid.UUID = Field(foreign_key="user.id", ondelete="CASCADE", index=True)
    #: ``None`` (with ``local_agent_id`` ``None``) = every cloud agent of the user.
    agent_id: uuid.UUID | None = Field(
        default=None, foreign_key="agent.id", ondelete="CASCADE"
    )
    #: A desktop local agent's id (canonical lowercase UUID); opaque to core.
    #: Never set together with ``agent_id``.
    local_agent_id: str | None = Field(default=None, max_length=36)
    source_id: str = Field(max_length=80)
    #: The source's label when the row was saved.
    source_name: str = Field(max_length=255)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class CapabilitySourceTrustPublic(SQLModel):
    id: uuid.UUID
    scope: CapabilityTrustScope
    agent_id: uuid.UUID | None = None
    local_agent_id: uuid.UUID | None = None
    agent_name: str | None = None
    source_id: str
    source_name: str
    created_at: datetime


class CapabilitySourceTrustCreate(SQLModel):
    scope: CapabilityTrustScope
    agent_id: uuid.UUID | None = None
    local_agent_id: uuid.UUID | None = None
    source_id: str = Field(max_length=255)


class CapabilitySourceTrustsPublic(SQLModel):
    data: list[CapabilitySourceTrustPublic]
    count: int
    policy: CapabilityPolicy
    #: Scopes this server accepts; desktop's probe for ``local_agent``.
    supported_scopes: list[str] = Field(default_factory=lambda: list(TRUST_SCOPES))
