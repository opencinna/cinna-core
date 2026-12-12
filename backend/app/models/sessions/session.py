import uuid
from datetime import datetime, UTC
from sqlmodel import SQLModel, Field, Column
from sqlalchemy import JSON, UniqueConstraint

from app.models.files.file_upload import FileUploadPublic


class Session(SQLModel, table=True):
    __tablename__ = "session"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    # Detached (NULL) when the environment is deleted; rebinds to the agent's active environment on next message
    environment_id: uuid.UUID | None = Field(
        default=None, foreign_key="agent_environment.id", ondelete="SET NULL"
    )
    agent_id: uuid.UUID | None = Field(
        default=None, foreign_key="agent.id", ondelete="SET NULL", index=True
    )
    user_id: uuid.UUID = Field(foreign_key="user.id", ondelete="CASCADE")
    user_workspace_id: uuid.UUID | None = Field(
        default=None, foreign_key="user_workspace.id", ondelete="CASCADE"
    )
    # Track which access token created this session (for A2A scope enforcement)
    access_token_id: uuid.UUID | None = Field(
        default=None, foreign_key="agent_access_tokens.id", ondelete="SET NULL"
    )
    # Track which input task spawned this session (for task management)
    source_task_id: uuid.UUID | None = Field(
        default=None, foreign_key="input_task.id", ondelete="SET NULL"
    )
    # Track which guest share created this session (for guest access)
    guest_share_id: uuid.UUID | None = Field(
        default=None, foreign_key="agent_guest_share.id", ondelete="SET NULL"
    )
    # Track which webapp share created this session (for webapp chat)
    webapp_share_id: uuid.UUID | None = Field(
        default=None, foreign_key="agent_webapp_share.id", ondelete="SET NULL"
    )
    title: str | None = None
    mode: str = "conversation"  # "building" | "conversation"
    status: str = "active"  # "active" | "paused" | "completed" | "error"
    interaction_status: str = ""  # "" (default/nothing happens) | "running" (active stream with agent-env) | "pending_stream" (waiting for env to activate or user to send next message)
    pending_messages_count: int = 0  # Number of user messages with sent_to_agent_status='pending'
    session_metadata: dict = Field(default_factory=dict, sa_column=Column(JSON))
    # To-do progress tracking from TodoWrite tool (list of TodoItem dicts)
    todo_progress: list | None = Field(default=None, sa_column=Column(JSON))
    # Agent-declared session outcome (set via update_session_state tool)
    result_state: str | None = None  # "completed" | "needs_input" | "error"
    result_summary: str | None = None  # Agent's summary/question/error description
    # `email_thread_id` / `sender_email` are retention-only, left over from the
    # deleted per-agent email integration: nothing writes either column any
    # more (the email *channel* keeps its thread state on
    # ChannelThreadBinding.thread_key instead), but historical rows still carry
    # values that `_build_session_context` forwards to the agent env.
    email_thread_id: str | None = None  # Email Message-ID for threading
    # How this session was opened. Written today as one of "channel_<type>"
    # (server channels — "channel_email", "channel_google_chat", ...), "a2a",
    # "app_mcp", "identity_mcp", "mcp", "acp", "task", "webhook", "schedule",
    # "external", or NULL for web-UI sessions. Historical rows may also carry
    # "email" from the deleted per-agent email integration — readers must still
    # tolerate it (see `_build_session_context`), but no producer emits it any
    # more.
    integration_type: str | None = None
    sender_email: str | None = None  # Original sender address
    streaming_started_at: datetime | None = None
    # MCP integration fields
    mcp_connector_id: uuid.UUID | None = Field(
        default=None, foreign_key="mcp_connector.id", ondelete="SET NULL"
    )
    mcp_session_id: str | None = Field(default=None)
    # Track which dashboard block triggered this session (for prompt action session reuse)
    dashboard_block_id: uuid.UUID | None = Field(
        default=None, foreign_key="user_dashboard_block.id", ondelete="SET NULL", index=True
    )
    # The dashboard whose chat this session is (one per dashboard and agent), or
    # the dashboard of the block whose prompt action opened it.
    dashboard_id: uuid.UUID | None = Field(
        default=None, foreign_key="user_dashboard.id", ondelete="SET NULL", index=True
    )
    # Track which user initiated this session via App MCP (for app_mcp sessions)
    caller_id: uuid.UUID | None = Field(
        default=None, foreign_key="user.id", ondelete="SET NULL", index=True
    )
    # Identity MCP fields (only populated for integration_type = "identity_mcp")
    # The user who initiated the request (caller, not session owner)
    identity_caller_id: uuid.UUID | None = Field(
        default=None, foreign_key="user.id", ondelete="SET NULL", index=True
    )
    # The binding selected in Stage 2 routing
    identity_binding_id: uuid.UUID | None = Field(
        default=None, foreign_key="identity_agent_binding.id", ondelete="SET NULL"
    )
    # The assignment linking binding to caller
    identity_binding_assignment_id: uuid.UUID | None = Field(
        default=None, foreign_key="identity_binding_assignment.id", ondelete="SET NULL"
    )
    # The user message last opened in this chat ("Open with agent"; latest
    # wins). No FK: the message may be purged. An agent's reply draft must
    # name it as ``reply_to``.
    opened_message_id: uuid.UUID | None = Field(default=None, nullable=True)
    # The chat carries another person's words (an opened message, an outside
    # task): nothing the agent creates here starts by itself.
    outside_origin: bool = Field(
        default=False, nullable=False, sa_column_kwargs={"server_default": "false"}
    )
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    last_message_at: datetime | None = None


class SessionMessage(SQLModel, table=True):
    __tablename__ = "message"
    __table_args__ = (UniqueConstraint("session_id", "sequence_number"),)

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    session_id: uuid.UUID = Field(foreign_key="session.id", ondelete="CASCADE")
    role: str  # "user" | "agent" | "system" — "agent" (not "assistant") matches
    # the A2A protocol's role enum so messages cross the A2A boundary without
    # translation; SDK-style sources using "assistant" (e.g. OpenCode adapter)
    # are mapped to "agent" on ingest.
    content: str
    sequence_number: int
    message_metadata: dict = Field(default_factory=dict, sa_column=Column(JSON))
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    tool_questions_status: str | None = None  # null | "unanswered" | "answered"
    answers_to_message_id: uuid.UUID | None = Field(default=None, foreign_key="message.id")
    status: str = ""  # "" | "user_interrupted" | "error" | "aborted"
    status_message: str | None = None  # Error details or interrupt reason
    sent_to_agent_status: str = "pending"  # "pending" | "sent" - tracks if user message was sent to agent-env
    # The authenticated user behind this message, set by the server only where
    # it proved one; NULL = not the owner (see services/agents/run_gate.py). No
    # FK: a deleted user's id can never equal an owner's. Not in MessagePublic.
    acting_user_id: uuid.UUID | None = None

    # Note: 'files' attribute is populated at runtime by service layer
    # (Not declared as Field to avoid SQLModel table column creation)


# Pydantic Schemas
class SessionCreate(SQLModel):
    agent_id: uuid.UUID  # Will use active environment
    title: str | None = None
    mode: str = "conversation"  # "building" | "conversation"
    guest_share_id: uuid.UUID | None = None  # Optional guest share link
    webapp_share_id: uuid.UUID | None = None  # Optional webapp share link
    dashboard_block_id: uuid.UUID | None = None  # Optional dashboard block that triggered this session


class SessionUpdate(SQLModel):
    title: str | None = None
    status: str | None = None
    interaction_status: str | None = None
    mode: str | None = None


class SessionPublic(SQLModel):
    id: uuid.UUID
    environment_id: uuid.UUID | None = None
    agent_id: uuid.UUID | None = None
    user_id: uuid.UUID
    user_workspace_id: uuid.UUID | None
    access_token_id: uuid.UUID | None
    source_task_id: uuid.UUID | None
    guest_share_id: uuid.UUID | None = None
    webapp_share_id: uuid.UUID | None = None
    title: str | None
    mode: str
    status: str
    interaction_status: str
    pending_messages_count: int
    result_state: str | None = None
    result_summary: str | None = None
    todo_progress: list | None = None
    email_thread_id: str | None = None
    integration_type: str | None = None
    sender_email: str | None = None
    streaming_started_at: datetime | None = None
    mcp_connector_id: uuid.UUID | None = None
    mcp_session_id: str | None = None
    dashboard_block_id: uuid.UUID | None = None
    dashboard_id: uuid.UUID | None = None
    caller_id: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime
    last_message_at: datetime | None


class SessionPublicExtended(SessionPublic):
    """Session with external session metadata"""
    external_session_id: str | None = None
    sdk_type: str | None = None
    agent_name: str | None = None
    agent_ui_color_preset: str | None = None
    message_count: int | None = None
    last_message_content: str | None = None
    session_metadata: dict | None = None
    caller_name: str | None = None
    caller_email: str | None = None


class SessionsPublic(SQLModel):
    data: list[SessionPublic]
    count: int


class SessionsPublicExtended(SQLModel):
    data: list[SessionPublicExtended]
    count: int


class MessageCreate(SQLModel):
    content: str
    answers_to_message_id: uuid.UUID | None = None
    file_ids: list[uuid.UUID] = Field(default_factory=list)
    page_context: str | None = None
    # JSON of what the owner sees on the dashboard (dashboard chat only).
    # Kept in message_metadata, never rendered; see dashboard_context.py.
    dashboard_context: str | None = None


class MessagePublic(SQLModel):
    id: uuid.UUID
    session_id: uuid.UUID
    role: str
    content: str
    sequence_number: int
    timestamp: datetime
    message_metadata: dict
    tool_questions_status: str | None
    answers_to_message_id: uuid.UUID | None
    status: str
    status_message: str | None
    sent_to_agent_status: str
    files: list[FileUploadPublic] = Field(default_factory=list)


class MessagesPublic(SQLModel):
    data: list[MessagePublic]
    count: int


class SessionCommandPublic(SQLModel):
    name: str
    description: str
    is_available: bool
    resolved_command: str | None = None  # Raw shell command for /run:<name> entries; None for static commands
    # What kind of entry this is, so the popup can label it. ``"command"`` is a
    # registered platform handler; ``"skill"`` is an agent skill, which is NOT a
    # handler — the text reaches the model, which decides to use the skill. The
    # distinction is user-visible (and read out by screen readers), so it is a
    # server-supplied field rather than a name-prefix guess in the client.
    kind: str = "command"


class SessionCommandsPublic(SQLModel):
    commands: list[SessionCommandPublic]
