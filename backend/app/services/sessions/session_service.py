from uuid import UUID
from datetime import datetime, UTC
import logging
import asyncio
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from app.services.server_channels.channel_conversation_context_service import ChannelContextResult
from sqlmodel import Session as DBSession, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.attributes import flag_modified
from app.models import Session, SessionCreate, SessionUpdate, Agent, AgentEnvironment
from app.services.agents import run_gate
from app.services.environments.env_audit import (
    bind_env_action_context,
    env_action_default,
)
from app.services.environments.env_audit.catalog import (
    ACTOR_USER,
    TRIGGER_SESSION_AUTOWAKE,
)
from app.models.mcp.mcp_connector import MCPConnector
from app.models.mcp.mcp_session_meta import MCPSessionMeta
from app.models.users.user import User
from app.core.db import create_session
from app.utils import create_task_with_error_logging

logger = logging.getLogger(__name__)

# (session_id, client_message_id) pairs whose send is in progress in this
# process. Closes the race between the dedupe lookup and the row insert in
# ``send_session_message``. Process-local, like the session lock.
_inflight_client_message_ids: set[tuple[UUID, str]] = set()


class SessionService:
    @staticmethod
    def create_session(
        db_session: DBSession,
        user_id: UUID,
        data: SessionCreate,
        access_token_id: UUID | None = None,
        source_task_id: UUID | None = None,
        email_thread_id: str | None = None,
        integration_type: str | None = None,
        sender_email: str | None = None,
        guest_share_id: UUID | None = None,
        webapp_share_id: UUID | None = None,
        dashboard_block_id: UUID | None = None,
        dashboard_id: UUID | None = None,
    ) -> Session | None:
        """
        Create session using agent's active environment.

        Args:
            db_session: Database session
            user_id: User ID creating the session
            data: Session creation data
            access_token_id: Optional access token ID (for A2A token-created sessions)
            source_task_id: Optional task ID that spawned this session (for task management)
            email_thread_id: Retention-era plumbing, and **dead**: no caller
                passes it. It survives the deleted per-agent email integration
                because historical `session` rows still carry the column (the
                email *channel* keeps its thread state on
                `ChannelThreadBinding.thread_key` instead). Kept so the write
                path can still set a column readers still forward.
            integration_type: How this session was opened. Written today as one
                of "channel_<type>" (server channels — "channel_email",
                "channel_google_chat", ...), "a2a", "app_mcp", "identity_mcp",
                "mcp", "acp", "task", "webhook", "schedule", "external", or None for
                web-UI sessions. Historical rows may also carry "email" from
                the deleted per-agent email integration — readers must still
                tolerate it, but no producer emits it any more.
            sender_email: The original sender's address. Dead for the same
                reason as `email_thread_id` and on the same terms: no caller
                passes it, historical rows still carry values.
            guest_share_id: Optional guest share ID (for guest share sessions)
            webapp_share_id: Optional webapp share ID (for webapp chat sessions)
            dashboard_block_id: Optional dashboard block ID (for prompt action session reuse)
            dashboard_id: The dashboard whose chat this session is. Without it,
                a session opened from one of the user's own dashboard blocks
                (a prompt action) gets that block's dashboard.
        """
        # Get agent to find active environment
        agent = db_session.get(Agent, data.agent_id)
        if not agent or not agent.active_environment_id:
            return None

        if source_task_id is not None:
            from app.models import InputTask
            from app.services.tasks.input_task_service import ValidationError

            # This row lock is shared with execution-marker PATCH. Keep it until
            # the session INSERT commits below: a marker cannot be claimed after
            # this check but before there is a session for PATCH to discover.
            task = db_session.exec(
                select(InputTask)
                .where(InputTask.id == source_task_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).one_or_none()
            if task is not None and task.external_executor:
                raise ValidationError(
                    f"Task is executed by {task.external_executor}. "
                    "Finish external work and clear external_executor before executing in cinna."
                )

        # Use guest_share_id from parameter or from data
        effective_guest_share_id = guest_share_id or data.guest_share_id
        effective_webapp_share_id = webapp_share_id or data.webapp_share_id
        effective_dashboard_block_id = dashboard_block_id or data.dashboard_block_id
        effective_dashboard_id = dashboard_id or SessionService._owned_block_dashboard_id(
            db_session, effective_dashboard_block_id, user_id
        )

        session = Session(
            environment_id=agent.active_environment_id,
            agent_id=agent.id,
            user_id=user_id,
            user_workspace_id=agent.user_workspace_id,
            access_token_id=access_token_id,
            source_task_id=source_task_id,
            guest_share_id=effective_guest_share_id,
            webapp_share_id=effective_webapp_share_id,
            dashboard_block_id=effective_dashboard_block_id,
            dashboard_id=effective_dashboard_id,
            title=data.title,
            mode=data.mode,
            email_thread_id=email_thread_id,
            integration_type=integration_type,
            sender_email=sender_email,
        )
        db_session.add(session)
        db_session.commit()
        db_session.refresh(session)
        return session

    @staticmethod
    def _owned_block_dashboard_id(
        db_session: DBSession, block_id: UUID | None, user_id: UUID
    ) -> UUID | None:
        """The dashboard of ``block_id`` when the user owns it; else None."""
        if block_id is None:
            return None
        from app.models.users.user_dashboard import UserDashboard, UserDashboardBlock

        block = db_session.get(UserDashboardBlock, block_id)
        dashboard = db_session.get(UserDashboard, block.dashboard_id) if block else None
        return dashboard.id if dashboard is not None and dashboard.owner_id == user_id else None

    @staticmethod
    def resolve_and_rebind_session_environment(
        db: DBSession, chat_session: Session
    ) -> AgentEnvironment | None:
        """
        Rebind the session to the agent's active environment (writes + commits) and return it.

        A session's environment_id can be stale — detached (NULL) after the old
        environment was deleted, or pointing at a non-active environment after
        the user activated a different one. In either case we want the session
        to follow the agent's current active environment so the next message
        lands in the right container.

        Side effect: when the session's environment_id needs to change, this
        method writes to ``chat_session`` and calls ``db.commit()`` — which
        will also flush any other pending changes on the same ``db``.

        Returns None if no usable environment exists (agent missing, or agent
        has no active_environment_id and the session's current env_id is stale).
        """
        agent = db.get(Agent, chat_session.agent_id) if chat_session.agent_id else None
        current_env = (
            db.get(AgentEnvironment, chat_session.environment_id)
            if chat_session.environment_id
            else None
        )
        active_env_id = agent.active_environment_id if agent else None

        # Already on the active env — nothing to do
        if current_env and active_env_id and current_env.id == active_env_id:
            return current_env

        if active_env_id:
            active_env = db.get(AgentEnvironment, active_env_id)
            if active_env and chat_session.environment_id != active_env.id:
                logger.info(
                    f"Rebinding session {chat_session.id}: environment_id "
                    f"{chat_session.environment_id} -> {active_env.id} "
                    f"(status={active_env.status})"
                )
                chat_session.environment_id = active_env.id
                db.add(chat_session)
                db.commit()
                return active_env

        return current_env

    @staticmethod
    def get_recent_block_session(
        db_session: DBSession,
        block_id: UUID,
        user_id: UUID,
        max_age_hours: int = 12,
    ) -> Session | None:
        """
        Find the most recent session tagged with a given dashboard block, where
        last_message_at is within the last max_age_hours hours.

        Returns None if no such session exists.
        """
        from datetime import timedelta
        cutoff = datetime.now(UTC) - timedelta(hours=max_age_hours)
        statement = (
            select(Session)
            .where(Session.dashboard_block_id == block_id)
            .where(Session.user_id == user_id)
            .where(Session.last_message_at >= cutoff)
            .order_by(Session.last_message_at.desc())
            .limit(1)
        )
        return db_session.exec(statement).first()

    @staticmethod
    def get_session_by_email_thread(
        db_session: DBSession,
        clone_agent_id: UUID,
        email_thread_id: str,
    ) -> Session | None:
        """Find an existing session by email thread ID on a specific clone agent."""
        stmt = select(Session).where(
            Session.agent_id == clone_agent_id,
            Session.email_thread_id == email_thread_id,
        )
        return db_session.exec(stmt).first()

    @staticmethod
    def get_session_by_context_id(
        db_session: DBSession,
        context_id: str,
        connector_id: UUID,
    ) -> Session | None:
        """
        Look up a platform session by context_id (which is the session's UUID).

        Verifies that the session belongs to the given connector to enforce
        cross-connector isolation.

        Returns:
            Session if found and belongs to connector, else None
        """
        try:
            session_uuid = UUID(context_id)
        except (ValueError, AttributeError):
            logger.debug("[MCP] Invalid context_id (not a UUID): %s", context_id)
            return None

        session = db_session.get(Session, session_uuid)
        if not session:
            logger.debug("[MCP] No session found for context_id=%s", context_id)
            return None

        if session.mcp_connector_id != connector_id:
            logger.warning(
                "[MCP] context_id=%s belongs to connector %s, not %s — rejected",
                context_id, session.mcp_connector_id, connector_id,
            )
            return None

        return session

    @staticmethod
    def get_or_create_mcp_session(
        db_session: DBSession,
        connector: MCPConnector,
        mcp_session_id: str | None = None,
        context_id: str | None = None,
        authenticated_user_id: UUID | None = None,
    ) -> tuple[Session, bool]:
        """
        Find or create a platform session for an MCP connector.

        Lookup strategy:
        1. By context_id (session UUID) — cross-connector verified
        2. If not found or not provided: create a new session

        mcp_session_id is NOT used for session lookup — it is only stored as
        metadata on newly created sessions. Claude Desktop reuses the same
        mcp_session_id across all chats, so using it for lookup would defeat
        per-chat isolation via context_id.

        Args:
            authenticated_user_id: OAuth-authenticated user ID. May differ from
                connector.owner_id when the owner grants access via allowed_emails.

        Returns:
            (session, is_new) tuple
        """
        connector_id = connector.id

        # Lookup by context_id (per-chat isolation)
        if context_id:
            session = SessionService.get_session_by_context_id(
                db_session, context_id, connector_id,
            )
            if session:
                logger.debug(
                    "[MCP] Reusing session by context_id=%s -> session=%s",
                    context_id, session.id,
                )
                return session, False

        # Create new session
        session_data = SessionCreate(
            agent_id=connector.agent_id,
            mode=connector.mode,
        )
        session = SessionService.create_session(
            db_session=db_session,
            user_id=connector.owner_id,
            data=session_data,
            integration_type="mcp",
        )
        if not session:
            raise ValueError(f"Failed to create session for connector {connector_id}")

        session.mcp_connector_id = connector_id
        if mcp_session_id:
            session.mcp_session_id = mcp_session_id
        db_session.add(session)
        db_session.flush()
        db_session.refresh(session)

        # Create MCPSessionMeta to track the authenticated user identity
        if authenticated_user_id:
            try:
                auth_user = db_session.get(User, authenticated_user_id)
                if auth_user:
                    meta = MCPSessionMeta(
                        session_id=session.id,
                        authenticated_user_id=authenticated_user_id,
                        authenticated_user_email=auth_user.email,
                        connector_id=connector_id,
                    )
                    db_session.add(meta)
                    logger.info(
                        "[MCP] Created MCPSessionMeta for session=%s | user=%s",
                        session.id, auth_user.email,
                    )
            except IntegrityError:
                db_session.rollback()
                logger.warning(
                    "[MCP] MCPSessionMeta already exists for session=%s", session.id,
                )
            except Exception:
                db_session.rollback()
                logger.exception(
                    "[MCP] Failed to create MCPSessionMeta for session=%s", session.id,
                )

        db_session.commit()

        logger.info(
            "[MCP] Created new session=%s | connector=%s",
            session.id, connector_id,
        )
        return session, True

    @staticmethod
    def get_session(db_session: DBSession, session_id: UUID) -> Session | None:
        """Get session by ID"""
        return db_session.get(Session, session_id)

    @staticmethod
    def activate_webapp_context(db_session: DBSession, session_id: UUID) -> bool:
        """
        Check if webapp context instructions have been sent for this session.

        If the 'webapp_actions_context_sent' flag is absent in session_metadata,
        sets it to True (committed immediately to prevent race conditions) and
        returns True — signalling the caller to include one-time extra instructions
        in the next agent payload.

        If the flag is already set, returns False — no action needed.

        Returns False (safe default) if the session cannot be found.

        This follows the same session_metadata flag pattern as 'recovery_pending'.
        """
        chat_session = db_session.get(Session, session_id)
        if not chat_session:
            logger.warning(
                "[webapp_context] Session %s not found — skipping extra instructions", session_id
            )
            return False

        if (chat_session.session_metadata or {}).get("webapp_actions_context_sent", False):
            return False  # Already active — no injection needed

        # First time: activate the flag and commit before payload is sent
        if not chat_session.session_metadata:
            chat_session.session_metadata = {}
        chat_session.session_metadata["webapp_actions_context_sent"] = True
        flag_modified(chat_session, "session_metadata")
        db_session.add(chat_session)
        db_session.commit()
        logger.info(
            "[webapp_context] Activated webapp_actions_context_sent flag for session %s", session_id
        )
        return True  # Just activated — caller should include extra instructions

    @staticmethod
    def update_session(
        db_session: DBSession, session_id: UUID, data: SessionUpdate
    ) -> Session | None:
        """Update session (title, status, mode)"""
        session = db_session.get(Session, session_id)
        if not session:
            return None

        update_dict = data.model_dump(exclude_unset=True)
        session.sqlmodel_update(update_dict)
        session.updated_at = datetime.now(UTC)

        db_session.add(session)
        db_session.commit()
        db_session.refresh(session)
        return session

    @staticmethod
    def update_session_status(
        db_session: DBSession, session_id: UUID, status: str
    ) -> Session | None:
        """
        Update session status.

        Valid statuses:
        - "active": Streaming is currently happening
        - "completed": All messages received successfully, nothing to process
        - "error": Server-side error occurred (SDK response failed, HTTP errors, etc.)
        - "paused": Not implemented yet
        """
        session = db_session.get(Session, session_id)
        if not session:
            return None

        session.status = status
        session.updated_at = datetime.now(UTC)

        db_session.add(session)
        db_session.commit()
        db_session.refresh(session)
        return session

    @staticmethod
    def update_interaction_status(
        db_session: DBSession,
        session_id: UUID,
        interaction_status: str,
        pending_messages_count: int | None = None
    ) -> Session | None:
        """
        Update session interaction status and optionally pending messages count.

        Valid interaction_status values:
        - "": No interaction in progress
        - "running": Streaming is currently happening
        - "pending_stream": Messages waiting to be processed

        Args:
            db_session: Database session
            session_id: Session UUID
            interaction_status: New interaction status
            pending_messages_count: Optional pending messages count (if None, not updated)
        """
        session = db_session.get(Session, session_id)
        if not session:
            return None

        session.interaction_status = interaction_status
        if pending_messages_count is not None:
            session.pending_messages_count = pending_messages_count
        session.updated_at = datetime.now(UTC)

        db_session.add(session)
        db_session.commit()
        db_session.refresh(session)
        return session

    @staticmethod
    async def clear_interaction_status(session_id: UUID, reason: str = "") -> None:
        """Defensively clear a session's ``interaction_status`` and notify the UI.

        Streaming normally clears ``interaction_status`` via the terminal
        STREAM_COMPLETED / STREAM_INTERRUPTED / STREAM_ERROR events. But if a
        stream task is cancelled or torn down before it can emit a terminal
        event (e.g. client disconnect, interrupt, an OpenCode answer turn that
        never finalized), the session would be left stuck showing "streaming".
        This helper is a best-effort safety net for those paths.

        Idempotent: only writes + emits when the session is found and currently
        has a non-empty ``interaction_status``, so calling it on an
        already-finalized stream is a no-op. Never raises — failures are logged.
        """
        try:
            with create_session() as db:
                session = db.get(Session, session_id)
                if not session or not session.interaction_status:
                    return
                session.interaction_status = ""
                session.streaming_started_at = None
                session.updated_at = datetime.now(UTC)
                user_id = session.user_id
                db.add(session)
                db.commit()

            logger.info(
                "Defensively cleared interaction_status for session %s%s",
                session_id, f" ({reason})" if reason else "",
            )

            await SessionService.emit_interaction_status_cleared(session_id, user_id)
        except Exception as exc:  # noqa: BLE001 — safety net must never raise
            logger.error(
                "Defensive interaction_status clear failed for session %s: %s",
                session_id, exc, exc_info=True,
            )

    @staticmethod
    async def emit_interaction_status_cleared(session_id: UUID, user_id: UUID) -> None:
        """Tell open chat windows the session's interaction status is idle.

        Best-effort: never raises.
        """
        try:
            from app.services.events.event_service import event_service
            status_meta = {"session_id": str(session_id), "interaction_status": ""}
            await event_service.emit_event(
                event_type="session_interaction_status_changed",
                model_id=session_id,
                meta=status_meta,
                user_id=user_id,
            )
            await event_service.emit_event(
                event_type="session_interaction_status_changed",
                model_id=session_id,
                meta=status_meta,
                room=f"session_{session_id}_stream",
            )
        except Exception as ws_err:  # noqa: BLE001 — WS emit is best-effort
            logger.error(
                "Failed to emit session_interaction_status_changed for "
                "cleared session %s: %s", session_id, ws_err,
            )
        # A cancelled or torn-down stream emits no STREAM_* event: let waiting
        # capability installs run. Best-effort; a repeat call is harmless.
        try:
            from app.services.addons.capability_proposal_service import (
                CapabilityProposalService,
            )

            create_task_with_error_logging(
                CapabilityProposalService.handle_stream_ended(
                    {"meta": {"session_id": str(session_id)}}
                ),
                task_name=f"capability_stream_cleared_{session_id}",
            )
        except Exception as cap_err:  # noqa: BLE001 — best-effort
            logger.error(
                "Capability proposal resume failed for cleared session %s: %s",
                session_id, cap_err,
            )

    @staticmethod
    def switch_mode(db_session: DBSession, session_id: UUID, new_mode: str) -> Session | None:
        """Switch session mode (building <-> conversation)"""
        session = db_session.get(Session, session_id)
        if not session:
            return None

        session.mode = new_mode
        session.updated_at = datetime.now(UTC)

        db_session.add(session)
        db_session.commit()
        db_session.refresh(session)
        return session

    @staticmethod
    def list_user_sessions(db_session: DBSession, user_id: UUID) -> list[Session]:
        """List all sessions for user"""
        statement = select(Session).where(Session.user_id == user_id)
        return list(db_session.exec(statement).all())

    @staticmethod
    def list_agent_sessions(db_session: DBSession, agent_id: UUID) -> list[Session]:
        """List all sessions for agent (across all environments)"""
        # Get all environments for this agent
        env_statement = select(AgentEnvironment).where(AgentEnvironment.agent_id == agent_id)
        environments = db_session.exec(env_statement).all()
        env_ids = [env.id for env in environments]

        if not env_ids:
            return []

        # Get all sessions for these environments
        statement = select(Session).where(Session.environment_id.in_(env_ids))
        return list(db_session.exec(statement).all())

    @staticmethod
    def list_environment_sessions(
        db_session: DBSession,
        environment_id: UUID,
        limit: int = 20,
        offset: int = 0,
        access_token_id: UUID | None = None,
    ) -> list[Session]:
        """
        List sessions for an environment with pagination and optional filtering.

        Args:
            db_session: Database session
            environment_id: Environment UUID to filter by
            limit: Max number of sessions to return
            offset: Offset for pagination
            access_token_id: If provided, only return sessions created by this access token

        Returns:
            List of Session objects ordered by created_at descending
        """
        from sqlmodel import desc

        query = (
            select(Session)
            .where(Session.environment_id == environment_id)
            .order_by(desc(Session.created_at))
            .offset(offset)
            .limit(limit)
        )

        # Filter by access token if provided
        if access_token_id is not None:
            query = query.where(Session.access_token_id == access_token_id)

        return list(db_session.exec(query).all())

    @staticmethod
    def list_task_sessions(
        db_session: DBSession,
        task_id: UUID,
        limit: int = 20,
        offset: int = 0,
    ) -> list[Session]:
        """
        List sessions spawned by a specific task.

        Args:
            db_session: Database session
            task_id: Task UUID to filter by
            limit: Max number of sessions to return
            offset: Offset for pagination

        Returns:
            List of Session objects ordered by created_at descending
        """
        from sqlmodel import desc

        query = (
            select(Session)
            .where(Session.source_task_id == task_id)
            .order_by(desc(Session.created_at))
            .offset(offset)
            .limit(limit)
        )

        return list(db_session.exec(query).all())

    @staticmethod
    def get_task_sessions_info(
        db_session: DBSession,
        task_id: UUID,
    ) -> tuple[int, UUID | None]:
        """
        Get sessions count and latest session ID for a task.

        Args:
            db_session: Database session
            task_id: Task UUID to filter by

        Returns:
            Tuple of (count, latest_session_id)
        """
        from sqlmodel import desc, func

        # Get count
        count_query = (
            select(func.count(Session.id))
            .where(Session.source_task_id == task_id)
        )
        count = db_session.exec(count_query).one() or 0

        # Get latest session ID
        latest_query = (
            select(Session.id)
            .where(Session.source_task_id == task_id)
            .order_by(desc(Session.created_at))
            .limit(1)
        )
        latest_session_id = db_session.exec(latest_query).first()

        return count, latest_session_id

    @staticmethod
    def _interrupt_external_session_best_effort(
        db_session: DBSession, session: Session
    ) -> None:
        """Best-effort cancel of the SDK generation behind a session.

        Deleting a backend session must also stop any in-flight generation in the
        agent environment, otherwise (for OpenCode) ``opencode serve`` keeps
        producing the orphaned answer and — because the SSE stream is serve-wide —
        it can bleed into the next session's stream. We reuse the existing chat
        interrupt plumbing (``/chat/interrupt/{external_session_id}`` on the env,
        which flags the active session and, for OpenCode, makes the streaming loop
        delete the opencode session).

        This is fire-and-forget: any failure (no external id, detached/unreachable
        environment, env down) is swallowed with a warning so deletion always
        succeeds. Called BEFORE the DB row is deleted so the session metadata and
        environment are still resolvable.
        """
        external_session_id = (session.session_metadata or {}).get("external_session_id")
        if not external_session_id:
            return
        if not session.environment_id:
            return

        environment = db_session.get(AgentEnvironment, session.environment_id)
        if not environment:
            return

        session_id = session.id

        try:
            from app.services.sessions.message_service import MessageService

            base_url = MessageService.get_environment_url(environment)
            auth_headers = MessageService.get_auth_headers(environment)
        except Exception as exc:  # noqa: BLE001 — best-effort, never block delete
            logger.warning(
                "Best-effort interrupt for deleted session %s failed: %s",
                session_id, exc,
            )
            return

        async def _interrupt() -> None:
            # Swallows everything: this is fire-and-forget, and it may run
            # detached from the caller (see the scheduling branch below), where
            # a raise would surface as an unhandled task error.
            try:
                await MessageService.forward_interrupt_to_environment(
                    base_url=base_url,
                    auth_headers=auth_headers,
                    external_session_id=external_session_id,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Best-effort interrupt for deleted session %s failed: %s",
                    session_id, exc,
                )

        # The delete route is sync, so normally this runs on a threadpool worker
        # with no loop of its own and asyncio.run is safe (forward_interrupt_to_
        # environment has its own 5s timeout). A caller that is already inside a
        # running loop is the exception: asyncio.run would raise there and leave
        # the coroutine un-awaited, so hand it to that loop instead.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(_interrupt())
        else:
            create_task_with_error_logging(_interrupt(), "session_delete_interrupt")

    @staticmethod
    def delete_session(db_session: DBSession, session_id: UUID) -> UUID | None:
        """Delete session.

        Returns:
            The source_task_id of the deleted session, or None if session not found
            or had no linked task.
        """
        session = db_session.get(Session, session_id)
        if not session:
            return None

        # Stop any in-flight SDK generation before removing the row so it does
        # not keep running as an orphan (best-effort; never blocks deletion).
        SessionService._interrupt_external_session_best_effort(db_session, session)

        source_task_id = session.source_task_id
        db_session.delete(session)
        db_session.commit()
        return source_task_id

    # External SDK session management methods

    @staticmethod
    def get_external_session_id(session: Session) -> str | None:
        """Get external SDK session ID from metadata"""
        return session.session_metadata.get("external_session_id")

    @staticmethod
    def set_external_session_id(
        db: DBSession,
        session: Session,
        external_session_id: str | None,
        sdk_type: str | None = None,
        session_protocol: str | None = None,
    ) -> Session:
        """
        Set external SDK session ID in metadata.
        Called after first message to SDK to store the session ID for resumption.

        Args:
            db: Database session
            session: Session to update
            external_session_id: External SDK session ID (None to clear)
            sdk_type: SDK type (optional)
            session_protocol: Protocol the id was created under, stored as
                ``session_metadata["external_session_protocol"]``. ``"acp"`` =
                an OpenCode 2.x (ACP) session id, which env-core may resume
                with ``session/load``; absent = an id from before the engine
                upgrade (OpenCode 1.x) or a Claude Code id. The marker always
                describes the stored id, so setting an id without a protocol
                drops any previous marker, and clearing the id clears it too.
        """
        if external_session_id is not None:
            session.session_metadata["external_session_id"] = external_session_id
            if sdk_type:
                session.session_metadata["sdk_type"] = sdk_type
            if session_protocol:
                session.session_metadata["external_session_protocol"] = session_protocol
            else:
                session.session_metadata.pop("external_session_protocol", None)
        else:
            # Clear external session ID
            session.session_metadata.pop("external_session_id", None)
            session.session_metadata.pop("sdk_type", None)
            session.session_metadata.pop("external_session_protocol", None)

        # Mark metadata as modified for SQLAlchemy
        flag_modified(session, "session_metadata")

        session.updated_at = datetime.now(UTC)
        db.add(session)
        db.commit()
        db.refresh(session)

        return session

    @staticmethod
    def get_sdk_type(session: Session) -> str | None:
        """Get SDK type from metadata"""
        return session.session_metadata.get("sdk_type")

    @staticmethod
    def should_create_new_sdk_session(session: Session) -> bool:
        """
        Determine if we should create a new SDK session or resume existing.

        Returns True if:
        - No external session ID exists
        - Session mode was just switched (different SDK type)
        """
        return not session.session_metadata.get("external_session_id")

    @staticmethod
    def clear_external_session(db: DBSession, session: Session) -> Session:
        """
        Clear external session metadata.
        Used when switching modes or restarting a session.
        """
        session.session_metadata.pop("external_session_id", None)
        session.session_metadata.pop("sdk_type", None)
        session.session_metadata.pop("last_sdk_message_id", None)
        session.session_metadata.pop("external_session_protocol", None)

        flag_modified(session, "session_metadata")

        session.updated_at = datetime.now(UTC)
        db.add(session)
        db.commit()
        db.refresh(session)

        return session

    @staticmethod
    def mark_session_for_recovery(
        db: DBSession, session: Session, *, acting_user_id: UUID | None = None
    ) -> bool:
        """Mark session for recovery. Clears external session and sets recovery_pending flag.

        Also detects if the last user message was followed only by system error
        messages (the typical failure pattern) and resets it to pending so it
        gets re-processed without creating a duplicate message.

        ``acting_user_id``: the authenticated user who asked. The message stays
        the agent owner's only if they are the owner.

        Returns:
            True if a resendable user message was found and reset to pending.
        """
        from app.models import SessionMessage

        session.session_metadata.pop("external_session_id", None)
        session.session_metadata.pop("sdk_type", None)
        session.session_metadata.pop("last_sdk_message_id", None)
        session.session_metadata.pop("external_session_protocol", None)
        session.session_metadata["recovery_pending"] = True
        flag_modified(session, "session_metadata")
        session.status = "active"
        session.updated_at = datetime.now(UTC)
        db.add(session)

        # Detect failed user message pattern: trailing system errors then a user message
        has_resendable = False
        messages = list(db.exec(
            select(SessionMessage)
            .where(SessionMessage.session_id == session.id)
            .order_by(SessionMessage.sequence_number.desc())
            .limit(20)
        ).all())

        # Walk backwards (messages are desc order): skip system error messages
        i = 0
        while i < len(messages) and messages[i].role == "system" and messages[i].status == "error":
            i += 1

        # If we skipped at least one error and the next message is a user message, reset it
        if i > 0 and i < len(messages) and messages[i].role == "user":
            messages[i].sent_to_agent_status = "pending"
            db.add(messages[i])
            run_gate.restamp_for_resend(db, messages[i], session, acting_user_id)
            has_resendable = True
            logger.info(f"Reset user message {messages[i].id} to pending for recovery resend")

        db.commit()
        db.refresh(session)
        return has_resendable

    @staticmethod
    def update_session_mode(
        db: DBSession,
        session: Session,
        new_mode: str,
        clear_external_session: bool = False
    ) -> Session:
        """
        Update session mode.

        Args:
            db: Database session
            session: Session to update
            new_mode: New mode ("building" | "conversation")
            clear_external_session: If True, clear external session ID
                                    (useful when switching between SDKs)
        """
        old_mode = session.mode
        session.mode = new_mode
        session.updated_at = datetime.now(UTC)

        # If switching modes and flag is set, clear external session
        if clear_external_session and old_mode != new_mode:
            session.session_metadata.pop("external_session_id", None)
            session.session_metadata.pop("sdk_type", None)
            session.session_metadata.pop("last_sdk_message_id", None)
            session.session_metadata.pop("external_session_protocol", None)

            flag_modified(session, "session_metadata")

        db.add(session)
        db.commit()
        db.refresh(session)

        return session

    # Event handlers for event bus integration
    # These handlers react to streaming events and update session status accordingly

    @staticmethod
    async def handle_stream_started(event_data: dict[str, Any]) -> None:
        """
        React to STREAM_STARTED events and update session status.

        When streaming starts:
        - Set interaction_status to "running"
        - Set status to "active"
        - Set streaming_started_at to now
        - Emit session_interaction_status_changed WS event

        Args:
            event_data: Full event dict with type, model_id, meta, user_id, timestamp
        """
        try:
            meta = event_data.get("meta", {})
            session_id = meta.get("session_id")

            if not session_id:
                logger.error(f"Invalid STREAM_STARTED event: missing session_id: {meta}")
                return

            # Use fresh database session to avoid conflicts
            with create_session() as db:
                session = db.get(Session, UUID(session_id))
                if not session:
                    logger.warning(f"Session {session_id} not found for STREAM_STARTED event")
                    return

                now = datetime.now(UTC)
                session.interaction_status = "running"
                session.status = "active"
                session.streaming_started_at = now
                session.updated_at = now
                user_id = session.user_id

                db.add(session)
                db.commit()

                logger.info(f"Session {session_id} status updated to 'active' with interaction_status 'running' (STREAM_STARTED)")

            # Emit session_interaction_status_changed WS event to user room
            try:
                from app.services.events.event_service import event_service
                status_meta = {
                    "session_id": session_id,
                    "interaction_status": "running",
                    "streaming_started_at": now.isoformat(),
                }
                await event_service.emit_event(
                    event_type="session_interaction_status_changed",
                    model_id=UUID(session_id),
                    meta=status_meta,
                    user_id=user_id,
                )
                # Also emit to session stream room so webapp viewers receive it
                await event_service.emit_event(
                    event_type="session_interaction_status_changed",
                    model_id=UUID(session_id),
                    meta=status_meta,
                    room=f"session_{session_id}_stream",
                )
            except Exception as ws_err:
                logger.error(f"Failed to emit session_interaction_status_changed: {ws_err}", exc_info=True)

        except Exception as e:
            logger.error(f"Error handling STREAM_STARTED event: {e}", exc_info=True)

    @staticmethod
    async def handle_stream_completed(event_data: dict[str, Any]) -> None:
        """
        React to STREAM_COMPLETED events and update session status.

        When streaming completes:
        - Clear interaction_status (set to empty string)
        - Clear streaming_started_at
        - Set status based on interruption:
          - If interrupted: "active" (user can continue)
          - If not interrupted: "completed"
        - Emit session_interaction_status_changed WS event

        Args:
            event_data: Full event dict with type, model_id, meta, user_id, timestamp
        """
        try:
            meta = event_data.get("meta", {})
            session_id = meta.get("session_id")
            was_interrupted = meta.get("was_interrupted", False)

            if not session_id:
                logger.error(f"Invalid STREAM_COMPLETED event: missing session_id: {meta}")
                return

            # Use fresh database session to avoid conflicts
            with create_session() as db:
                session = db.get(Session, UUID(session_id))
                if not session:
                    logger.warning(f"Session {session_id} not found for STREAM_COMPLETED event")
                    return

                session.interaction_status = ""
                session.streaming_started_at = None

                # Integration sessions (MCP, email, A2A) stay "active" for
                # multi-turn conversation.  Only web-UI sessions (no
                # integration_type) transition to "completed".
                if session.integration_type:
                    session.status = "active"
                else:
                    session.status = "active" if was_interrupted else "completed"

                session.updated_at = datetime.now(UTC)
                user_id = session.user_id

                db.add(session)
                db.commit()

                status_msg = (
                    f"'active' (integration={session.integration_type})"
                    if session.integration_type
                    else f"'active' (interrupted)" if was_interrupted else "'completed'"
                )
                logger.info(f"Session {session_id} status updated to {status_msg} with interaction_status cleared (STREAM_COMPLETED)")

            # Emit session_interaction_status_changed WS event to user room
            try:
                from app.services.events.event_service import event_service
                status_meta = {
                    "session_id": session_id,
                    "interaction_status": "",
                }
                await event_service.emit_event(
                    event_type="session_interaction_status_changed",
                    model_id=UUID(session_id),
                    meta=status_meta,
                    user_id=user_id,
                )
                # Also emit to session stream room so webapp viewers receive it
                await event_service.emit_event(
                    event_type="session_interaction_status_changed",
                    model_id=UUID(session_id),
                    meta=status_meta,
                    room=f"session_{session_id}_stream",
                )
            except Exception as ws_err:
                logger.error(f"Failed to emit session_interaction_status_changed: {ws_err}", exc_info=True)

        except Exception as e:
            logger.error(f"Error handling STREAM_COMPLETED event: {e}", exc_info=True)

    @staticmethod
    async def handle_stream_error(event_data: dict[str, Any]) -> None:
        """
        React to STREAM_ERROR events and update session status.

        When streaming encounters an error:
        - Clear interaction_status
        - Clear streaming_started_at
        - Set status to "error"
        - Emit session_interaction_status_changed WS event

        Args:
            event_data: Full event dict with type, model_id, meta, user_id, timestamp
        """
        try:
            meta = event_data.get("meta", {})
            session_id = meta.get("session_id")
            error_type = meta.get("error_type", "Unknown")

            if not session_id:
                logger.error(f"Invalid STREAM_ERROR event: missing session_id: {meta}")
                return

            # Use fresh database session to avoid conflicts
            with create_session() as db:
                session = db.get(Session, UUID(session_id))
                if not session:
                    logger.warning(f"Session {session_id} not found for STREAM_ERROR event")
                    return

                session.interaction_status = ""
                session.streaming_started_at = None
                session.status = "error"
                session.updated_at = datetime.now(UTC)
                user_id = session.user_id

                db.add(session)
                db.commit()

                logger.info(f"Session {session_id} status updated to 'error' (STREAM_ERROR: {error_type})")

            # Emit session_interaction_status_changed WS event to user room
            try:
                from app.services.events.event_service import event_service
                status_meta = {
                    "session_id": session_id,
                    "interaction_status": "",
                }
                await event_service.emit_event(
                    event_type="session_interaction_status_changed",
                    model_id=UUID(session_id),
                    meta=status_meta,
                    user_id=user_id,
                )
                # Also emit to session stream room so webapp viewers receive it
                await event_service.emit_event(
                    event_type="session_interaction_status_changed",
                    model_id=UUID(session_id),
                    meta=status_meta,
                    room=f"session_{session_id}_stream",
                )
            except Exception as ws_err:
                logger.error(f"Failed to emit session_interaction_status_changed: {ws_err}", exc_info=True)

        except Exception as e:
            logger.error(f"Error handling STREAM_ERROR event: {e}", exc_info=True)

    @staticmethod
    async def handle_stream_interrupted(event_data: dict[str, Any]) -> None:
        """
        React to STREAM_INTERRUPTED events and update session status.

        When streaming is interrupted:
        - Clear interaction_status
        - Clear streaming_started_at
        - Set status to "active" (user can continue)
        - Emit session_interaction_status_changed WS event

        Args:
            event_data: Full event dict with type, model_id, meta, user_id, timestamp
        """
        try:
            meta = event_data.get("meta", {})
            session_id = meta.get("session_id")

            if not session_id:
                logger.error(f"Invalid STREAM_INTERRUPTED event: missing session_id: {meta}")
                return

            # Use fresh database session to avoid conflicts
            with create_session() as db:
                session = db.get(Session, UUID(session_id))
                if not session:
                    logger.warning(f"Session {session_id} not found for STREAM_INTERRUPTED event")
                    return

                session.interaction_status = ""
                session.streaming_started_at = None
                session.status = "active"
                session.updated_at = datetime.now(UTC)
                user_id = session.user_id

                db.add(session)
                db.commit()

                logger.info(f"Session {session_id} status updated to 'active' with interaction_status cleared (STREAM_INTERRUPTED)")

            # Emit session_interaction_status_changed WS event to user room
            try:
                from app.services.events.event_service import event_service
                status_meta = {
                    "session_id": session_id,
                    "interaction_status": "",
                }
                await event_service.emit_event(
                    event_type="session_interaction_status_changed",
                    model_id=UUID(session_id),
                    meta=status_meta,
                    user_id=user_id,
                )
                # Also emit to session stream room so webapp viewers receive it
                await event_service.emit_event(
                    event_type="session_interaction_status_changed",
                    model_id=UUID(session_id),
                    meta=status_meta,
                    room=f"session_{session_id}_stream",
                )
            except Exception as ws_err:
                logger.error(f"Failed to emit session_interaction_status_changed: {ws_err}", exc_info=True)

        except Exception as e:
            logger.error(f"Error handling STREAM_INTERRUPTED event: {e}", exc_info=True)

    @staticmethod
    async def auto_generate_session_title(
        session_id: UUID,
        first_message_content: str,
        get_fresh_db_session: callable,
        user_id: UUID | None = None,
    ) -> None:
        """
        Auto-generate session title from first message if no title exists.
        Runs asynchronously in the background.

        Args:
            session_id: Session UUID
            first_message_content: Content of the first message
            get_fresh_db_session: Callable that returns a fresh DB session (context manager)
            user_id: Optional user ID for per-user AI provider routing
        """
        logger.info(f"[DEBUG] Starting auto_generate_session_title for session {session_id}")
        logger.info(f"[DEBUG] First message content (first 100 chars): {first_message_content[:100]}")

        try:
            from app.services.ai_functions.ai_functions_service import AIFunctionsService

            # Load user for availability check (personal key routing)
            user_for_check = None
            if user_id:
                with get_fresh_db_session() as db:
                    from app.models.users.user import User as UserModel
                    user_for_check = db.get(UserModel, user_id)

            # Check if AIFunctionsService is available (system or personal key)
            is_available = AIFunctionsService.is_available(user_for_check)
            logger.info(f"[DEBUG] AIFunctionsService.is_available() = {is_available}")

            if is_available:
                # Generate title using LLM (with optional per-user provider routing)
                logger.info(f"[DEBUG] Calling AIFunctionsService.generate_session_title")

                def _generate_title_in_thread():
                    """Run title generation in a thread with its own db session."""
                    if user_id:
                        with get_fresh_db_session() as db:
                            from app.models.users.user import User as UserModel
                            user = db.get(UserModel, user_id)
                            return AIFunctionsService.generate_session_title(
                                first_message_content, user, db
                            )
                    return AIFunctionsService.generate_session_title(first_message_content)

                title = await asyncio.to_thread(_generate_title_in_thread)
                logger.info(f"[DEBUG] Generated title: {title}")

                # Only update if we got a valid title
                if not title:
                    logger.warning(f"[DEBUG] Generated title is empty, skipping update")
                    return

                # Update session with generated title
                logger.info(f"[DEBUG] Updating session {session_id} with title: {title}")
                with get_fresh_db_session() as db:
                    updated_session = SessionService.update_session(
                        db_session=db,
                        session_id=session_id,
                        data=SessionUpdate(title=title)
                    )
                    if updated_session:
                        logger.info(f"[DEBUG] Session updated successfully. New title: {updated_session.title}")
                    else:
                        logger.warning(f"[DEBUG] Session {session_id} not found when updating title")
                logger.info(f"Generated session title asynchronously: {title}")
            else:
                # If no LLM available, set truncated message immediately
                logger.info(f"[DEBUG] No LLM available, using fallback title")
                fallback_title = first_message_content[:100]
                if len(first_message_content) > 100:
                    fallback_title += "..."

                logger.info(f"[DEBUG] Fallback title: {fallback_title}")
                with get_fresh_db_session() as db:
                    updated_session = SessionService.update_session(
                        db_session=db,
                        session_id=session_id,
                        data=SessionUpdate(title=fallback_title)
                    )
                    if updated_session:
                        logger.info(f"[DEBUG] Session updated with fallback title. New title: {updated_session.title}")
                    else:
                        logger.warning(f"[DEBUG] Session {session_id} not found when updating fallback title")
                logger.info(f"Set fallback session title (no LLM): {fallback_title}")

        except Exception as e:
            # If title generation fails, don't update the title at all - just log and return
            logger.error(f"[DEBUG] Exception in auto_generate_session_title: {e}", exc_info=True)
            logger.warning(f"Failed to generate session title asynchronously, leaving title unchanged: {e}")

    @staticmethod
    def ensure_title_for_new_session(
        *,
        session_id: UUID,
        first_message_content: str,
        get_fresh_db_session: callable,
        user_id: UUID | None = None,
    ) -> None:
        """Fire-and-forget background title generation for a new session.

        Safe to call before any install-readiness gate check — the title
        is derived from user input, not from an LLM reply to the install's
        agent. Falls back to a truncated message body when no AI provider
        is available.
        """
        create_task_with_error_logging(
            SessionService.auto_generate_session_title(
                session_id=session_id,
                first_message_content=first_message_content,
                get_fresh_db_session=get_fresh_db_session,
                user_id=user_id,
            ),
            task_name=f"auto_generate_title_session_{session_id}",
        )

    @staticmethod
    async def _ensure_env_for_command_handler(
        *,
        content: str,
        session_id: UUID,
        command_env_id: UUID,
        environment_status: str | None,
        get_fresh_db_session: callable,
    ) -> tuple[bool, dict | None]:
        """Wake the env for a ``requires_running_environment`` slash command.

        Centralises the Phase 1.5 gate that auto-wakes a suspended/stopped
        environment before dispatching a sync command handler (parity with
        ``/run:<name>`` and LLM messages, which wake the env via
        :meth:`initiate_stream`).

        Reuses ``environment_status`` already resolved in Phase 1 — no fresh
        DB read needed, since
        :meth:`ensure_environment_ready_for_streaming` is itself a no-op when
        the env is already running.

        Args:
            content: Raw message content (used to look up the handler).
            session_id: Session UUID.
            command_env_id: Environment UUID the command will execute against.
            environment_status: Latest known status of the env (from Phase 1).
            get_fresh_db_session: Fresh-session factory passed through to the
                wake-up call.

        Returns:
            Tuple ``(env_was_woken, error_short_circuit_or_None)``:

            - ``env_was_woken`` is True only when a wake-up was actually
              dispatched. Callers should propagate this as
              ``env_wake_initiated`` in the result dict so upstream channels
              (e.g. A2A) can surface a "starting up..." notice.
            - ``error_short_circuit_or_None`` is a dict to return immediately
              from :meth:`send_session_message` when wake-up fails (carries an
              ``action="error"`` + friendly message). The UI chat route maps
              this to HTTP 500; A2A surfaces the text on its SSE error path.
        """
        from app.services.agents.command_service import CommandService
        # Import commands module to ensure handlers are registered before we
        # consult ``requires_running_environment``.
        import app.services.agents.commands  # noqa: F401

        if not CommandService.requires_running_environment(content):
            return False, None
        if environment_status == "running":
            return False, None

        command_name_for_lookup, _ = CommandService.parse_command(content)
        try:
            await SessionService.ensure_environment_ready_for_streaming(
                session_id=session_id,
                get_fresh_db_session=get_fresh_db_session,
                timeout_seconds=120,
            )
        except (ValueError, RuntimeError) as e:
            logger.warning(
                f"Failed to wake environment {command_env_id} for "
                f"command {command_name_for_lookup}: {e}"
            )
            return False, {
                "action": "error",
                "message": (
                    f"Failed to start the agent environment: {str(e)}"
                ),
            }
        return True, None

    @staticmethod
    async def send_session_message(
        session_id: UUID | None,
        user_id: UUID,
        content: str,
        file_ids: list[UUID] | None = None,
        answers_to_message_id: UUID | None = None,
        get_fresh_db_session: callable = None,
        initiate_streaming: bool = True,
        agent_id: UUID | None = None,
        access_token_id: UUID | None = None,
        backend_base_url: str | None = None,
        page_context: str | None = None,
        integration_type: str | None = None,
        *,
        uploader_user_id: UUID | None = None,
        redelivered_file_ids: set[UUID] | None = None,
        channel_context: "ChannelContextResult | None" = None,
        context_binding_id: UUID | None = None,
        external_message_id: str | None = None,
        channel_reply_target: dict[str, Any] | None = None,
        client_message_id: str | None = None,
        dashboard_context: str | None = None,
        acting_user_id: UUID | None = None,
    ) -> dict[str, Any]:
        """
        Send a message to a session and optionally initiate streaming.

        This method encapsulates the full flow of sending a message:
        1. Gets existing session or creates new one (if agent_id provided)
        2. Validates session ownership and existence
        3. If files attached and env not running, waits for environment activation
        4. Handles file attachments if present
        5. Creates user message with sent_to_agent_status='pending'
        6. Delegates to initiate_stream() for processing (if initiate_streaming=True)

        This is the centralized entry point for sending messages to sessions,
        used by both API endpoints and internal services (like handover, A2A).

        Args:
            session_id: Session UUID (can be None if agent_id is provided to create new session)
            user_id: User ID (for ownership validation)
            content: Message content
            file_ids: Optional list of file IDs to attach
            answers_to_message_id: Optional message ID being answered
            get_fresh_db_session: Callable that returns a fresh DB session (context manager)
                                 If None, uses default engine session
            initiate_streaming: If True (default), calls initiate_stream() to start
                               background streaming via WebSocket. If False, just creates
                               the message and returns session info for manual streaming
                               (used by A2A handler for SSE streaming).
            agent_id: Optional agent ID for creating a new session (required if session_id is None)
            access_token_id: Optional access token ID (for A2A token-created sessions)
            page_context: Optional JSON string with schema.org microdata and selected text from the
                          webapp iframe. Stored in message_metadata so it is available when building
                          the agent prompt (via collect_pending_messages) without being rendered in
                          the chat UI as part of message content.
            integration_type: Optional integration source stamped on newly created sessions
                               ("email", "a2a", "external", "app_mcp", "identity_mcp", etc.).
                               Ignored when resuming an existing session (session_id provided).
            uploader_user_id: Who actually uploaded the files in ``file_ids``,
                when that is not the session owner. **Never request data and
                never a value a caller computes from a payload.** There is
                exactly one non-``None`` caller — the server-channel inbound
                pipeline — and it passes an already-*enforced*
                ``binding.user_id``; the authorisation that this uploader may
                write into this session was established upstream by
                ``assert_access``, which re-reads the whole grant on every
                message. This parameter answers *who uploaded these bytes*,
                not *may they*. ``None`` collapses to the session-owner
                behaviour every other caller has always had.
            redelivered_file_ids: Passthrough to
                ``MessageService.prepare_user_message_with_files`` — the ids
                that are a redelivery of a message that already owns them, and
                so may be re-attached although they are no longer
                ``"temporary"``. Same single caller and the same bound: it
                exempts the **named ids** and nothing else. See that method for
                the full contract before adding a second caller.
            dashboard_context: Optional, already sanitized JSON of what the
                owner sees on the dashboard (``dashboard_context.sanitize``).
                Stored in message_metadata like ``page_context``;
                collect_pending_messages injects it as ``<dashboard_context>``.
            client_message_id: Caller-supplied message id (A2A ``messageId``).
                Stored in the user row's ``message_metadata`` and, for an
                existing session, used to dedupe: a resend returns
                ``{"action": "duplicate", "message_id", "pending"}`` before
                any command runs or any row is written. **Callers passing it must
                already have authorized the caller for ``session_id``**: a resend
                that races an in-flight send returns ``duplicate`` before this
                method's ownership check (it carries no message id).

        Returns:
            dict with status information:
            {
                "action": "streaming" | "pending" | "no_pending_messages" | "error" | "message_created" | "command_executed" | "queued" | "duplicate",
                "message": str,
                "pending_count": int,
                "files_attached": int (if files present),
                "session_id": UUID (always included),
                "environment_id": UUID (if initiate_streaming=False),
                "external_session_id": str | None (if initiate_streaming=False),
                "env_wake_initiated": True (only present when a sync slash command
                    triggered an auto-wake of a suspended/stopped environment;
                    callers — notably A2A — can branch on
                    ``result.get("env_wake_initiated")`` to emit a
                    "starting up..." notice. Omitted when no wake-up was
                    needed.)
            }
        """
        if client_message_id is not None and not client_message_id.strip():
            client_message_id = None

        # Process-local claim on (session, client message id): closes the race
        # between the dedupe lookup and the row insert in the impl. Only for
        # existing sessions: a new session cannot hold a duplicate.
        claim_key = (session_id, client_message_id) if session_id and client_message_id else None
        if claim_key is not None:
            if claim_key in _inflight_client_message_ids:
                return {
                    "action": "duplicate",
                    "session_id": session_id,
                    "message_id": None,
                    "pending": False,
                    "message": "Message already received",
                }
            _inflight_client_message_ids.add(claim_key)
        try:
            return await SessionService._send_session_message_impl(
                session_id,
                user_id,
                content,
                file_ids,
                answers_to_message_id,
                get_fresh_db_session,
                initiate_streaming,
                agent_id,
                access_token_id,
                backend_base_url,
                page_context,
                integration_type,
                uploader_user_id=uploader_user_id,
                redelivered_file_ids=redelivered_file_ids,
                channel_context=channel_context,
                context_binding_id=context_binding_id,
                external_message_id=external_message_id,
                channel_reply_target=channel_reply_target,
                client_message_id=client_message_id,
                dedupe=claim_key is not None,
                dashboard_context=dashboard_context,
                acting_user_id=acting_user_id,
            )
        finally:
            if claim_key is not None:
                _inflight_client_message_ids.discard(claim_key)

    @staticmethod
    async def _send_session_message_impl(
        session_id: UUID | None,
        user_id: UUID,
        content: str,
        file_ids: list[UUID] | None = None,
        answers_to_message_id: UUID | None = None,
        get_fresh_db_session: callable = None,
        initiate_streaming: bool = True,
        agent_id: UUID | None = None,
        access_token_id: UUID | None = None,
        backend_base_url: str | None = None,
        page_context: str | None = None,
        integration_type: str | None = None,
        *,
        uploader_user_id: UUID | None = None,
        redelivered_file_ids: set[UUID] | None = None,
        channel_context: "ChannelContextResult | None" = None,
        context_binding_id: UUID | None = None,
        external_message_id: str | None = None,
        channel_reply_target: dict[str, Any] | None = None,
        client_message_id: str | None = None,
        dedupe: bool = False,
        dashboard_context: str | None = None,
        acting_user_id: UUID | None = None,
    ) -> dict[str, Any]:
        """Body of ``send_session_message``; see there.

        ``dedupe``: look up ``client_message_id`` in the session (after the
        ownership check, before any command runs or any row is written). The
        caller holds the in-flight claim.
        """
        # Default get_fresh_db_session if not provided
        if get_fresh_db_session is None:
            get_fresh_db_session = create_session

        live_file_ids = list(file_ids or [])
        if channel_context:
            file_ids = list(dict.fromkeys([*live_file_ids, *channel_context.file_ids]))
            redelivered_file_ids = set(redelivered_file_ids or ()) | channel_context.reused_file_ids
        has_files = bool(file_ids)
        environment_id: UUID | None = None
        environment_status: str | None = None

        # Phase 1: Get/create session and validate (collect IDs for later use)
        with get_fresh_db_session() as db:
            chat_session: Session | None = None

            # Get existing session or create new one
            if session_id:
                chat_session = SessionService.get_session(db, session_id)
                if not chat_session:
                    return {"action": "error", "message": "Session not found"}
            elif agent_id:
                # Create new session for the agent
                session_data = SessionCreate(
                    agent_id=agent_id,
                    mode="conversation",
                )
                chat_session = SessionService.create_session(
                    db_session=db,
                    user_id=user_id,
                    data=session_data,
                    access_token_id=access_token_id,
                    integration_type=integration_type,
                )
                if not chat_session:
                    return {"action": "error", "message": "Failed to create session"}
                session_id = chat_session.id
                logger.info(f"Created new session {session_id} for agent {agent_id}")
            else:
                return {"action": "error", "message": "Either session_id or agent_id must be provided"}

            # Validate ownership
            if chat_session.user_id != user_id:
                return {"action": "error", "message": "Not enough permissions"}

            # Get environment info — rebinds detached/stale sessions to the agent's active env
            environment = SessionService.resolve_and_rebind_session_environment(db, chat_session)
            if not environment:
                return {"action": "error", "message": "Agent has no active environment"}

            environment_id = environment.id
            environment_status = environment.status
            agent_id_for_command = chat_session.agent_id

        # Phase 1.2: Client message id dedupe (existing sessions only), before
        # any command runs or any row is written.
        if dedupe:
            from app.services.sessions.message_service import MessageService

            with get_fresh_db_session() as db:
                existing = MessageService.find_user_message_by_client_id(
                    db, session_id, client_message_id,
                )
                if existing is not None:
                    return {
                        "action": "duplicate",
                        "session_id": session_id,
                        "message_id": existing.id,
                        "pending": existing.sent_to_agent_status == "pending",
                        "message": "Message already received",
                    }

        client_id_metadata: dict[str, str] = (
            {"client_message_id": client_message_id} if client_message_id else {}
        )

        # Phase 1.5: Check for slash commands (e.g., /files)
        # Commands are handled locally without an LLM call.
        from app.services.agents.command_service import CommandService
        # Import commands module to ensure handlers are registered
        import app.services.agents.commands  # noqa: F401

        if CommandService.is_command(content):
            from app.services.agents.command_service import CommandContext
            from app.services.sessions.message_service import MessageService
            from app.services.events.event_service import event_service
            from app.core.config import settings
            from app.services.agents.agent_service import AgentService

            # Commands use the agent's active environment (not the session's
            # potentially stale one) so they work even when the session was
            # created against a previously stopped environment.
            command_env_id = environment_id
            with get_fresh_db_session() as db:
                agent = AgentService.get_agent_with_environment(db, agent_id_for_command)
                if agent and agent.active_environment_id:
                    command_env_id = agent.active_environment_id

            context = CommandContext(
                session_id=session_id,
                environment_id=command_env_id,
                agent_id=agent_id_for_command,
                user_id=user_id,
                access_token_id=access_token_id,
                frontend_host=settings.FRONTEND_HOST,
                backend_base_url=backend_base_url or "",
                acting_user_id=acting_user_id,
            )

            # If this handler requires a running env and the env isn't running,
            # auto-wake it before dispatch (parity with /run:<name>, which
            # wakes the env via initiate_stream). On failure we short-circuit
            # with action="error" + friendly message so the UI chat route
            # maps it to a clean HTTP 500 with detail (see messages.py:186)
            # and A2A's SSE error path surfaces the same text (see
            # a2a_request_handler.py). Mirrors the file-upload wakeup
            # failure precedent below — no DB message rows are created on
            # this path. The ``env_wake_initiated`` flag is propagated into
            # the result dict so upstream channels (A2A) can surface a
            # "starting up..." notice without re-snapshotting env status.
            env_was_woken, wakeup_error = await SessionService._ensure_env_for_command_handler(
                content=content,
                session_id=session_id,
                command_env_id=command_env_id,
                environment_status=environment_status,
                get_fresh_db_session=get_fresh_db_session,
            )
            if wakeup_error is not None:
                # Wake-up was attempted but failed; surface the same flag so
                # callers (A2A) can correlate the error with an env wake.
                wakeup_error["env_wake_initiated"] = True
                return wakeup_error

            # Create user message (marked "sent" to skip LLM streaming for sync commands,
            # or "pending" for streaming commands that need async dispatch)
            # We execute the command first (sync path) to get result.routing.
            result = await CommandService.execute(content, context)

            # --- Streaming command path (e.g., /run:name) ---
            if result.routing == "command_stream":
                # Determine the command_name label for metadata
                stripped_content = content.strip()
                # Use the full slash command text as typed (e.g., "/run:check")
                command_label = stripped_content.split()[0] if stripped_content else "/run"
                SessionService._audit_run_command(
                    context, command_label, result.resolved_command, get_fresh_db_session
                )

                with get_fresh_db_session() as db:
                    user_msg = MessageService.create_message(
                        session=db,
                        session_id=session_id,
                        role="user",
                        content=content,
                        sent_to_agent_status="pending",  # queued for async streaming
                        acting_user_id=acting_user_id,
                        message_metadata={
                            **({"channel_reply_target": channel_reply_target} if channel_reply_target else {}),
                            **client_id_metadata,
                            "command": True,
                            "command_name": command_label,
                            "routing": "command_stream",
                            "resolved_command": result.resolved_command,
                            "exec_command_short_name": result.exec_command_short_name,
                        },
                    )

                # Title generation for sessions still missing a title (before
                # streaming). We can't gate on "session was created in this
                # call" because channel adapters (A2A, App MCP, web-UI,
                # scheduler) resolve/create the session via
                # ``ChannelIngestionService`` *before* calling here and always
                # pass an existing ``session_id``. Gate strictly on missing
                # title, mirroring the unconditional check in
                # ``initiate_stream`` (line ~1572).
                with get_fresh_db_session() as db:
                    chat_session = SessionService.get_session(db, session_id)
                    if chat_session and (not chat_session.title or chat_session.title.strip() == ""):
                        SessionService.ensure_title_for_new_session(
                            session_id=session_id,
                            first_message_content=content,
                            get_fresh_db_session=get_fresh_db_session,
                            user_id=user_id,
                        )

                # Initiate streaming — same call as for LLM messages
                if initiate_streaming:
                    await SessionService.initiate_stream(
                        session_id=session_id,
                        get_fresh_db_session=get_fresh_db_session,
                    )

                queued_result: dict[str, Any] = {
                    "action": "queued",
                    "session_id": session_id,
                    "pending_count": 1,
                }
                if env_was_woken:
                    queued_result["env_wake_initiated"] = True
                return queued_result

            # --- Synchronous command path (all other commands, including /run list mode) ---
            with get_fresh_db_session() as db:
                user_msg = MessageService.create_message(
                    session=db,
                    session_id=session_id,
                    role="user",
                    content=content,
                    sent_to_agent_status="sent",
                    message_metadata=client_id_metadata or None,
                    acting_user_id=acting_user_id,
                )

            # Create system message with response (commands are deterministic, not LLM)
            command_name = content.strip().split()[0]
            with get_fresh_db_session() as db:
                agent_msg = MessageService.create_message(
                    session=db,
                    session_id=session_id,
                    role="system",
                    content=result.content,
                    message_metadata={
                        "command": True,
                        "command_name": command_name,
                        # Presentation hint for the chat UI — "notice" renders in
                        # the shared system block, "document" in the wide
                        # markdown panel. See ``CommandResult.display``.
                        "command_display": result.display,
                    },
                    answers_to_message_id=user_msg.id,
                    sent_to_agent_status="sent",
                    status="error" if result.is_error else "",
                )

            # Emit WS events for real-time UI update. The event mirrors the row
            # we just persisted, so it announces itself as ``system`` — a slash
            # command is deterministic local output, never agent speech, and a
            # live "assistant" event would contradict what the same message
            # renders as after a reload.
            await event_service.emit_stream_event(session_id, "system", {
                "type": "system",
                "content": result.content,
                "event_seq": 1,
                "metadata": {"command": True, "command_name": command_name},
            })
            await event_service.emit_stream_event(session_id, "stream_completed", {
                "status": "completed",
                "session_id": str(session_id),
            })

            # Title generation for sessions still missing a title.
            # Sync slash commands never reach ``initiate_stream`` — its
            # unconditional title-gen at line ~1572 doesn't run for them, so
            # we have to fire it from here. Gate strictly on missing title
            # (see the streaming command path above for the same rationale).
            with get_fresh_db_session() as db:
                chat_session = SessionService.get_session(db, session_id)
                if chat_session and (not chat_session.title or chat_session.title.strip() == ""):
                    SessionService.ensure_title_for_new_session(
                        session_id=session_id,
                        first_message_content=content,
                        get_fresh_db_session=get_fresh_db_session,
                        user_id=user_id,
                    )

            command_result: dict[str, Any] = {
                "action": "command_executed",
                "message": result.content,
                "session_id": session_id,
                "pending_count": 0,
            }
            if env_was_woken:
                command_result["env_wake_initiated"] = True
            return command_result

        # Phase 2: If files attached and environment not running, wait for activation
        # This must be done BEFORE file upload because upload_files_to_agent_env
        # requires the environment to be running.
        if has_files and environment_status != "running":
            logger.info(
                f"Files attached but environment {environment_id} is {environment_status}, "
                "waiting for environment to be ready before file upload..."
            )
            try:
                await SessionService.ensure_environment_ready_for_streaming(
                    session_id=session_id,
                    get_fresh_db_session=get_fresh_db_session,
                    timeout_seconds=120
                )
                logger.info(f"Environment {environment_id} ready for file upload")
            except Exception as e:
                logger.error(f"Failed to activate environment for file upload: {e}", exc_info=True)
                return {"action": "error", "message": f"Failed to activate environment: {str(e)}"}

        # Phase 3: Create message (with file upload if needed)
        with get_fresh_db_session() as db:
            from app.services.sessions.message_service import MessageService

            # Re-fetch session in fresh context
            chat_session = SessionService.get_session(db, session_id)
            if not chat_session:
                return {"action": "error", "message": "Session not found"}

            # Build message_metadata: include page_context if provided so that
            # collect_pending_messages can inject it as an XML block into the
            # agent-bound content without it being stored in message.content
            # (and therefore never rendered in the chat UI).
            base_message_metadata: dict = dict(client_id_metadata)
            if channel_reply_target:
                base_message_metadata["channel_reply_target"] = channel_reply_target
            if page_context:
                base_message_metadata["page_context"] = page_context
            if dashboard_context:
                base_message_metadata["dashboard_context"] = dashboard_context

            context_transaction = channel_context is not None and context_binding_id is not None
            uploaded_file_paths: dict[UUID, str] | None = None
            if context_transaction and has_files:
                try:
                    # Complete every awaited file operation before FOR UPDATE.
                    # A second coroutine can otherwise synchronously block this
                    # event loop while the lock holder waits for the network.
                    uploaded_file_paths = await MessageService.upload_user_message_files(
                        session=db, file_ids=file_ids, environment_id=chat_session.environment_id,
                        user_id=user_id, uploader_user_id=uploader_user_id,
                        redelivered_file_ids=redelivered_file_ids,
                        acting_user_id=acting_user_id,
                    )
                except Exception as error:
                    db.rollback()
                    logger.exception("Failed to upload channel files before ingestion")
                    return {"action": "error", "message": f"Failed to prepare message with files: {error}"}
            if context_transaction:
                from app.services.server_channels.channel_conversation_context_service import ChannelConversationContextService
                try:
                    channel_context, duplicate = ChannelConversationContextService.reconcile_context(
                        db=db, binding_id=context_binding_id, context=channel_context,
                        external_message_id=external_message_id,
                    )
                except Exception:
                    db.rollback()
                    logger.exception("Failed to lock channel context for ingestion")
                    return {"action": "error", "message": "Failed to prepare channel message"}
                if duplicate:
                    db.commit()
                    return {"action": "pending", "session_id": session_id, "message": "Message already received"}
                file_ids = list(dict.fromkeys([*live_file_ids, *channel_context.file_ids]))
                has_files = bool(file_ids)
            if context_transaction and (channel_context.transcript or channel_context.truncated or channel_context.degraded_reason):
                base_message_metadata["agent_context_prefix"] = channel_context.transcript
                MessageService.create_message(
                    session=db, session_id=session_id, role="system",
                    content=channel_context.transcript or "",
                    message_metadata=channel_context.message_metadata,
                    sent_to_agent_status="sent", commit=False,
                )

            if has_files:
                try:
                    if context_transaction:
                        # No await until the binding lock is released by commit:
                        # transfer paths were prepared before reconciliation.
                        user_message, message_content_for_agent = MessageService.create_user_message_with_uploaded_files(
                            session=db, session_id=session_id, message_content=content,
                            file_ids=file_ids, agent_file_paths=uploaded_file_paths or {},
                            answers_to_message_id=answers_to_message_id,
                            message_metadata=base_message_metadata,
                            agent_context_prefix=channel_context.transcript,
                            acting_user_id=acting_user_id, commit=False,
                        )
                    else:
                        # Prepare user message with files (uploads to agent-env)
                        user_message, message_content_for_agent = await MessageService.prepare_user_message_with_files(
                            session=db,
                            session_id=session_id,
                            message_content=content,
                            file_ids=file_ids,
                            environment_id=chat_session.environment_id,
                            user_id=user_id,
                            answers_to_message_id=answers_to_message_id,
                            message_metadata=base_message_metadata,
                            uploader_user_id=uploader_user_id,
                            redelivered_file_ids=redelivered_file_ids,
                            acting_user_id=acting_user_id,
                        )
                    logger.info(f"Prepared message with {len(file_ids)} files for session {session_id}")
                except Exception as e:
                    if context_transaction:
                        db.rollback()
                    logger.error(f"Failed to prepare message with files: {e}", exc_info=True)
                    return {"action": "error", "message": f"Failed to prepare message with files: {str(e)}"}
            else:
                # Create user message without files
                user_message = MessageService.create_message(
                    session=db,
                    session_id=session_id,
                    role="user",
                    content=content,
                    answers_to_message_id=answers_to_message_id,
                    message_metadata=base_message_metadata if base_message_metadata else None,
                    acting_user_id=acting_user_id,
                    commit=not context_transaction,
                )
                logger.info(f"Created user message for session {session_id}")

            if context_transaction:
                from app.services.server_channels.channel_conversation_context_service import ChannelConversationContextService
                try:
                    ChannelConversationContextService.stage_ingest(
                        db=db, binding_id=context_binding_id, context=channel_context,
                        external_message_id=external_message_id, live_char_count=len(content),
                    )
                    db.commit()
                except Exception:
                    db.rollback()
                    logger.exception("Failed to persist channel turn and context")
                    return {"action": "error", "message": "Failed to persist channel message"}

            # If not initiating streaming, return session info for manual streaming
            if not initiate_streaming:
                # Auto-generate session title for sessions still missing a title.
                # This handles cases where ``initiate_stream`` won't be called
                # (e.g., A2A SSE streaming, which kicks ``SessionStreamProcessor``
                # itself). Gate strictly on missing title — channel adapters
                # resolve/create sessions before calling here, so any
                # "newly created" flag here would be unreliable.
                if not chat_session.title or chat_session.title.strip() == "":
                    logger.info(f"[DEBUG] Session {session_id} has no title. Creating title generation task...")
                    SessionService.ensure_title_for_new_session(
                        session_id=session_id,
                        first_message_content=content,
                        get_fresh_db_session=get_fresh_db_session,
                        user_id=user_id,
                    )
                external_session_id = chat_session.session_metadata.get("external_session_id") if chat_session.session_metadata else None
                result = {
                    "action": "message_created",
                    "message": "Message created, ready for manual streaming",
                    "pending_count": 1,
                    "session_id": session_id,
                    "environment_id": chat_session.environment_id,
                    "external_session_id": external_session_id,
                }
                if has_files:
                    result["files_attached"] = len(file_ids)
                return result

        # Phase 4: Delegate to initiate_stream to decide when to stream
        # Note: We exit the DB session context before calling initiate_stream
        # because it will create its own fresh sessions
        result = await SessionService.initiate_stream(
            session_id=session_id,
            get_fresh_db_session=get_fresh_db_session
        )

        # Always include session_id in result
        result["session_id"] = session_id

        # Add files info to result if files were attached
        if has_files:
            result["files_attached"] = len(file_ids)

        return result

    @staticmethod
    async def initiate_stream(
        session_id: UUID,
        get_fresh_db_session: callable
    ) -> dict[str, Any]:
        """
        Initiate streaming for a session's pending messages.

        This method checks if the environment is ready and either:
        - Starts streaming immediately if environment is running
        - Marks session as pending_stream if environment is not ready
        - Starts environment activation if environment is suspended

        This is the central orchestration point for deciding when to stream.

        Args:
            session_id: Session UUID
            get_fresh_db_session: Callable that returns a fresh DB session (context manager)

        Returns:
            dict with status information:
            {
                "action": "streaming" | "pending" | "no_pending_messages",
                "message": str,
                "pending_count": int
            }
        """
        with get_fresh_db_session() as db:
            from app.services.sessions.message_service import MessageService

            # Get session via service
            session = SessionService.get_session(db, session_id)
            if not session:
                return {"action": "error", "message": "Session not found"}

            # Get agent
            agent = db.get(Agent, session.agent_id)
            if not agent:
                return {"action": "error", "message": "Agent not found"}

            # Resolve environment — rebinds detached/stale sessions to the agent's active env
            environment = SessionService.resolve_and_rebind_session_environment(db, session)
            if not environment:
                return {"action": "error", "message": "Agent has no active environment"}

            # Check if there are pending messages
            concatenated_content, pending_messages = MessageService.collect_pending_messages(db, session_id)

            if not pending_messages:
                logger.info(f"No pending messages for session {session_id}")
                return {
                    "action": "no_pending_messages",
                    "message": "No pending messages to process",
                    "pending_count": 0
                }

            # Auto-generate session title from first message if no title exists.
            # Runs before the install readiness gate so that gate-blocked sessions
            # (incomplete or broken credentials) still get a title from the user's
            # message — the title is derived from user input, not from any LLM reply.
            # Use the raw first-message body rather than ``concatenated_content``
            # so the title isn't polluted by injected ``Uploaded files:`` prefixes
            # or ``<page_context>`` XML blocks added by collect_pending_messages.
            if not session.title or session.title.strip() == "":
                logger.info(f"[DEBUG] Session {session_id} has no title (title='{session.title}'). Creating title generation task...")
                SessionService.ensure_title_for_new_session(
                    session_id=session_id,
                    first_message_content=pending_messages[0].content,
                    get_fresh_db_session=get_fresh_db_session,
                    user_id=session.user_id,
                )
                logger.info(f"[DEBUG] Title generation task created for session {session_id}")
            else:
                logger.info(f"[DEBUG] Session {session_id} already has title: '{session.title}'. Skipping title generation.")

            # ── Phase 4: install readiness gate ───────────────────────
            # Inserted before the env-ready / activation branches so an
            # install with empty placeholder credentials never spins up
            # the env (or calls the LLM) on a doomed message. The gate
            # is a stateless read; we synthesise a system reply here and
            # short-circuit. See plan §6.2 (chat rendering).
            gate_short_circuit = await SessionService._maybe_short_circuit_with_gate(
                db=db,
                chat_session=session,
                agent=agent,
                pending_messages=pending_messages,
            )
            if gate_short_circuit is not None:
                return gate_short_circuit

            # Check environment status
            if environment.status in ("suspended", "stopped"):
                logger.info(f"Environment {environment.id} is {environment.status}, initiating start...")

                # Store IDs for background task (avoid passing detached ORM objects)
                environment_id_for_activation = environment.id
                agent_id_for_activation = agent.id
                env_was_suspended = environment.status == "suspended"

                # Start activation in background
                from app.services.environments.bring_up_lock import BringUpCancelled
                from app.services.environments.environment_service import EnvironmentService

                async def _start_with_fresh_session():
                    """Wrapper to fetch objects with a fresh DB session"""
                    with get_fresh_db_session() as fresh_db:
                        fresh_env = fresh_db.get(AgentEnvironment, environment_id_for_activation)
                        fresh_agent = fresh_db.get(Agent, agent_id_for_activation)
                        if not fresh_env or not fresh_agent:
                            logger.error(f"Could not fetch environment or agent for activation")
                            return False

                        lifecycle_manager = EnvironmentService.get_lifecycle_manager()
                        try:
                            with env_action_default(trigger=TRIGGER_SESSION_AUTOWAKE, actor_type=ACTOR_USER, actor_user_id=fresh_agent.owner_id):
                                if env_was_suspended:
                                    # Use optimized activation for suspended environments
                                    return await lifecycle_manager.activate_suspended_environment(
                                        db_session=fresh_db,
                                        environment=fresh_env,
                                        agent=fresh_agent,
                                        emit_events=True
                                    )
                                else:
                                    # Use full start for stopped environments
                                    return await lifecycle_manager.start_environment(
                                        db_session=fresh_db,
                                        environment=fresh_env,
                                        agent=fresh_agent,
                                        reuse_if_running=True,
                                    )
                        except BringUpCancelled as e:
                            # The operation that cancelled it also settles the parked sessions.
                            logger.info(f"Start of environment {environment_id_for_activation}: {e}")
                            return False

                create_task_with_error_logging(
                    bind_env_action_context(_start_with_fresh_session()),
                    task_name=f"start_environment_{environment_id_for_activation}"
                )

                # Mark session as pending stream
                session.interaction_status = "pending_stream"
                session.pending_messages_count = len(pending_messages)
                db.add(session)
                db.commit()

                logger.info(f"Environment start initiated, session {session_id} marked as pending_stream")
                return {
                    "action": "pending",
                    "message": "Environment is starting, messages will be processed once ready",
                    "pending_count": len(pending_messages)
                }

            elif environment.status == "running":
                logger.info(f"Environment {environment.id} is running, starting stream for session {session_id}")

                # Expiring OAuth credentials are refreshed by
                # SessionStreamProcessor._process_inner right before streaming.

                # The session row shows the stream only once it has begun; until
                # then this keeps an automatic suspend away.
                environment.last_activity_at = datetime.now(UTC)
                db.add(environment)
                db.commit()

                # Environment is ready - start streaming in background
                # The actual streaming will be done by process_pending_messages
                create_task_with_error_logging(
                    MessageService.process_pending_messages(
                        session_id=session_id,
                        get_fresh_db_session=get_fresh_db_session
                    ),
                    task_name=f"process_pending_messages_{session_id}"
                )

                return {
                    "action": "streaming",
                    "message": f"Processing {len(pending_messages)} pending message(s)",
                    "pending_count": len(pending_messages)
                }

            else:
                # Environment in other state (activating, building, error, etc.)
                logger.info(f"Environment {environment.id} status is {environment.status}, marking session as pending_stream")

                session.interaction_status = "pending_stream"
                session.pending_messages_count = len(pending_messages)
                db.add(session)
                db.commit()

                return {
                    "action": "pending",
                    "message": f"Environment is {environment.status}, messages will be processed once ready",
                    "pending_count": len(pending_messages)
                }

    @staticmethod
    async def _maybe_short_circuit_with_gate(
        db: DBSession,
        chat_session: Session,
        agent: Agent,
        pending_messages: list,
    ) -> dict[str, Any] | None:
        """Run the install readiness gate; short-circuit when not ready.

        Phase 4 of the install-experience-redesign plan. When an install
        has empty placeholder credentials (or broken publisher creds) we
        synthesise a system-role reply via :class:`InstallGateDispatcher`,
        mark pending user messages as sent (they'll never reach the LLM),
        and emit ``INSTALL_SETUP_REQUIRED`` (plus ``PUBLISHER_CREDENTIAL_BROKEN``
        when applicable) over WS. Returns the streaming-action dict the
        caller should propagate, or ``None`` when the gate passes.
        """
        from app.services.bundles.install_gate_dispatcher import InstallGateDispatcher

        result = InstallGateDispatcher.check(db, agent)
        if result is None:
            return None

        logger.info(
            "Install readiness gate blocking session %s (status=%s, %d missing)",
            chat_session.id, result.status, len(result.missing),
        )

        # Persist gate reply + scrub pending messages so they never
        # restream against the LLM.
        InstallGateDispatcher.persist_for_session(
            db,
            session_id=chat_session.id,
            gate_result=result,
            pending_message_ids=[m.id for m in pending_messages],
        )

        # Reset pending count; we did not flip interaction_status to
        # "running" because the env was never engaged.
        chat_session.pending_messages_count = 0
        db.add(chat_session)
        db.commit()

        # Stream the synthesised reply to any open chat-session room.
        await InstallGateDispatcher.emit_chat_stream(
            session_id=chat_session.id,
            gate_result=result,
        )

        # WS event so the install detail page can show its banner.
        await InstallGateDispatcher.emit_events(
            agent=agent,
            gate_result=result,
            channel="chat",
            session_id=chat_session.id,
        )

        return {
            "action": "setup_required",
            "message": result.user_message,
            "pending_count": 0,
            "setup_url": result.setup_url,
            "gate_status": result.status,
        }

    @staticmethod
    async def _activate_environment_and_wait(
        environment_id: UUID,
        agent_id: UUID,
        get_fresh_db_session: callable,
        timeout_seconds: int = 120
    ) -> tuple[AgentEnvironment, Agent]:
        """
        Activate a suspended environment and wait for it to become ready.

        This is a shared helper used by both UI and A2A flows when synchronous
        activation is needed.

        Args:
            environment_id: Environment UUID
            agent_id: Agent UUID
            get_fresh_db_session: Callable that returns a fresh DB session (context manager)
            timeout_seconds: Maximum time to wait for activation (default 120s)

        Returns:
            tuple: (environment, agent) when ready

        Raises:
            RuntimeError: If activation fails or times out
        """
        import time
        from app.services.environments.environment_service import EnvironmentService

        logger.info(f"Activating environment {environment_id} synchronously...")

        with get_fresh_db_session() as db:
            environment = db.get(AgentEnvironment, environment_id)
            agent = db.get(Agent, agent_id)

            if not environment or not agent:
                raise RuntimeError("Environment or agent not found")

            lifecycle_manager = EnvironmentService.get_lifecycle_manager()

            # Activate synchronously and wait for it
            with env_action_default(trigger=TRIGGER_SESSION_AUTOWAKE, actor_type=ACTOR_USER, actor_user_id=agent.owner_id):
                await lifecycle_manager.activate_suspended_environment(
                    db_session=db,
                    environment=environment,
                    agent=agent,
                    emit_events=True
                )

        # Refresh and verify
        with get_fresh_db_session() as db:
            environment = db.get(AgentEnvironment, environment_id)
            agent = db.get(Agent, agent_id)

            if environment.status != "running":
                raise RuntimeError(f"Environment activation failed, status: {environment.status}")

            return environment, agent

    @staticmethod
    async def _wait_for_environment_ready(
        environment_id: UUID,
        agent_id: UUID,
        get_fresh_db_session: callable,
        timeout_seconds: int = 120
    ) -> tuple[AgentEnvironment, Agent]:
        """
        Wait for an environment that's already starting/activating to become ready.

        Handles both:
        - 'activating' status (suspended environments being reactivated)
        - 'starting' status (stopped environments being started)

        Args:
            environment_id: Environment UUID
            agent_id: Agent UUID
            get_fresh_db_session: Callable that returns a fresh DB session (context manager)
            timeout_seconds: Maximum time to wait (default 120s)

        Returns:
            tuple: (environment, agent) when ready

        Raises:
            RuntimeError: If start/activation fails or times out
        """
        import time

        logger.info(f"Waiting for environment {environment_id} to become ready...")
        start_time = time.time()

        while time.time() - start_time < timeout_seconds:
            with get_fresh_db_session() as db:
                environment = db.get(AgentEnvironment, environment_id)

                if environment.status == "running":
                    agent = db.get(Agent, agent_id)
                    logger.info(f"Environment {environment_id} is now running")
                    return environment, agent

                if environment.status == "error":
                    raise RuntimeError(f"Environment activation failed: {environment.status_message}")

                if environment.status not in ["activating", "starting"]:
                    raise RuntimeError(f"Environment in unexpected status: {environment.status}")

            await asyncio.sleep(2)

        raise RuntimeError(f"Timeout waiting for environment activation ({timeout_seconds}s)")

    @staticmethod
    async def _start_stopped_environment_and_wait(
        environment_id: UUID,
        agent_id: UUID,
        get_fresh_db_session: callable,
        timeout_seconds: int = 120
    ) -> tuple[AgentEnvironment, Agent]:
        """
        Start a stopped environment and wait for it to become ready.

        This is similar to _activate_environment_and_wait but uses start_environment()
        instead of activate_suspended_environment() since stopped environments may
        need full container setup.

        Args:
            environment_id: Environment UUID
            agent_id: Agent UUID
            get_fresh_db_session: Callable that returns a fresh DB session (context manager)
            timeout_seconds: Maximum time to wait for start (default 120s)

        Returns:
            tuple: (environment, agent) when ready

        Raises:
            RuntimeError: If start fails or times out
        """
        from app.services.environments.environment_service import EnvironmentService

        logger.info(f"Starting stopped environment {environment_id} synchronously...")

        with get_fresh_db_session() as db:
            environment = db.get(AgentEnvironment, environment_id)
            agent = db.get(Agent, agent_id)

            if not environment or not agent:
                raise RuntimeError("Environment or agent not found")

            lifecycle_manager = EnvironmentService.get_lifecycle_manager()

            # Start the environment (this handles both new and existing containers)
            with env_action_default(trigger=TRIGGER_SESSION_AUTOWAKE, actor_type=ACTOR_USER, actor_user_id=agent.owner_id):
                await lifecycle_manager.start_environment(
                    db_session=db,
                    environment=environment,
                    agent=agent,
                    reuse_if_running=True,
                )

        # Refresh and verify
        with get_fresh_db_session() as db:
            environment = db.get(AgentEnvironment, environment_id)
            agent = db.get(Agent, agent_id)

            if environment.status != "running":
                raise RuntimeError(f"Environment start failed, status: {environment.status}")

            return environment, agent

    @staticmethod
    def _audit_run_command(
        context: Any,
        command_label: str,
        resolved_command: str | None,
        get_fresh_db_session: Any,
    ) -> None:
        """Audit a chat ``/run:<cmd>`` dispatch as a ``run_command`` read row.

        Best-effort: an outer actor/trigger (scheduler, A2A) wins over the
        session user / ``chat_command`` defaults.
        """
        from app.services.environments.env_audit import EnvAuditWriter
        from app.services.environments.env_audit.catalog import (
            ACTION_RUN_COMMAND,
            TRIGGER_CHAT_COMMAND,
        )
        from app.services.environments.env_audit.output_capture import redact_command

        try:
            environment = None
            if context.environment_id is not None:
                with get_fresh_db_session() as db:
                    environment = db.get(AgentEnvironment, context.environment_id)
            with env_action_default(
                actor_type=ACTOR_USER,
                actor_user_id=context.user_id,
                trigger=TRIGGER_CHAT_COMMAND,
            ):
                EnvAuditWriter.record_read(
                    context.environment_id,
                    context.agent_id,
                    ACTION_RUN_COMMAND,
                    meta={
                        "command_name": command_label,
                        "command": redact_command(resolved_command or "", environment),
                    },
                )
        except Exception as e:
            logger.debug(f"run_command audit failed for session {context.session_id}: {e}")

    @staticmethod
    async def _restart_errored_environment_and_wait(
        environment_id: UUID,
        agent_id: UUID,
        get_fresh_db_session: callable,
        timeout_seconds: int = 120
    ) -> tuple[AgentEnvironment, Agent]:
        """
        Restart an environment that is in error state and wait for it to become ready.

        Uses restart_environment() (stop + start) to recover from error state,
        since the environment may be in a bad state that needs cleanup first.

        Args:
            environment_id: Environment UUID
            agent_id: Agent UUID
            get_fresh_db_session: Callable that returns a fresh DB session (context manager)
            timeout_seconds: Maximum time to wait for restart (default 120s)

        Returns:
            tuple: (environment, agent) when ready

        Raises:
            RuntimeError: If restart fails or times out
        """
        from app.services.environments.environment_service import EnvironmentService

        logger.info(f"Restarting errored environment {environment_id} synchronously...")

        with get_fresh_db_session() as db:
            environment = db.get(AgentEnvironment, environment_id)
            agent = db.get(Agent, agent_id)

            if not environment or not agent:
                raise RuntimeError("Environment or agent not found")

            lifecycle_manager = EnvironmentService.get_lifecycle_manager()

            # Restart the environment (stop + start) to recover from error state.
            # Concurrent requests land here together: the first one restarts,
            # the others wait for it and reuse the result.
            with env_action_default(trigger=TRIGGER_SESSION_AUTOWAKE, actor_type=ACTOR_USER, actor_user_id=agent.owner_id):
                await lifecycle_manager.restart_environment(
                    db_session=db,
                    environment=environment,
                    agent=agent,
                    reuse_if_running=True,
                )

        # Refresh and verify
        with get_fresh_db_session() as db:
            environment = db.get(AgentEnvironment, environment_id)
            agent = db.get(Agent, agent_id)

            if environment.status != "running":
                raise RuntimeError(f"Environment restart failed, status: {environment.status}")

            return environment, agent

    @staticmethod
    async def ensure_environment_ready_for_streaming(
        session_id: UUID,
        get_fresh_db_session: callable,
        timeout_seconds: int = 120
    ) -> tuple[AgentEnvironment, Agent]:
        """
        Ensure environment is ready for streaming (blocking).

        This method checks if the environment is ready to accept streaming requests.
        If the environment is suspended or stopped, it starts it and waits for it to become ready.

        This is a BLOCKING method suitable for A2A streaming where we need
        the environment to be running before we can stream (unlike UI flow which uses
        WebSocket events for async notification).

        Handles:
        - 'suspended' environments: Uses optimized activation (skips container setup)
        - 'stopped' environments: Uses full start (may need container setup)
        - 'activating'/'starting' environments: Waits for them to complete

        Args:
            session_id: Session UUID
            get_fresh_db_session: Callable that returns a fresh DB session (context manager)
            timeout_seconds: Maximum time to wait for start/activation (default 120s)

        Returns:
            tuple: (environment, agent) when ready

        Raises:
            ValueError: If session/environment/agent not found
            RuntimeError: If environment is in an error state or timeout waiting for start/activation
        """
        with get_fresh_db_session() as db:
            session = SessionService.get_session(db, session_id)
            if not session:
                raise ValueError("Session not found")

            agent = db.get(Agent, session.agent_id)
            if not agent:
                raise ValueError("Agent not found")

            environment = SessionService.resolve_and_rebind_session_environment(db, session)
            if not environment:
                raise ValueError("Agent has no active environment")

            initial_status = environment.status
            environment_id = environment.id
            agent_id = agent.id

        # If already running, return immediately
        if initial_status == "running":
            with get_fresh_db_session() as db:
                environment = db.get(AgentEnvironment, environment_id)
                agent = db.get(Agent, agent_id)
                return environment, agent

        # If suspended, activate it synchronously using shared helper
        if initial_status == "suspended":
            return await SessionService._activate_environment_and_wait(
                environment_id=environment_id,
                agent_id=agent_id,
                get_fresh_db_session=get_fresh_db_session,
                timeout_seconds=timeout_seconds
            )

        # If stopped, start it synchronously using shared helper
        if initial_status == "stopped":
            return await SessionService._start_stopped_environment_and_wait(
                environment_id=environment_id,
                agent_id=agent_id,
                get_fresh_db_session=get_fresh_db_session,
                timeout_seconds=timeout_seconds
            )

        # If activating or starting, wait for it to complete using shared helper
        if initial_status in ("activating", "starting"):
            return await SessionService._wait_for_environment_ready(
                environment_id=environment_id,
                agent_id=agent_id,
                get_fresh_db_session=get_fresh_db_session,
                timeout_seconds=timeout_seconds
            )

        # If error, try to restart it (stop + start) to recover
        if initial_status == "error":
            return await SessionService._restart_errored_environment_and_wait(
                environment_id=environment_id,
                agent_id=agent_id,
                get_fresh_db_session=get_fresh_db_session,
                timeout_seconds=timeout_seconds
            )

        # Other statuses (building, etc.) - cannot proceed
        raise RuntimeError(f"Environment is not ready for streaming, status: {initial_status}")

    @staticmethod
    async def handle_environment_activated(event_data: dict[str, Any]) -> None:
        """
        React to ENVIRONMENT_ACTIVATED events and process pending messages.

        When an environment is activated, this method:
        - Finds all sessions with pending_stream status for this environment
        - Calls initiate_stream() for each session to process pending messages

        Args:
            event_data: Full event dict with type, model_id, meta, user_id, timestamp
        """
        try:
            meta = event_data.get("meta", {})
            environment_id = meta.get("environment_id")

            if not environment_id:
                logger.error(f"Invalid ENVIRONMENT_ACTIVATED event: missing environment_id: {meta}")
                return

            logger.info(f"Processing ENVIRONMENT_ACTIVATED event for environment {environment_id}")

            with create_session() as db:
                SessionService.resume_parked_sessions(db, UUID(environment_id))

        except Exception as e:
            logger.error(f"Error handling ENVIRONMENT_ACTIVATED event: {e}", exc_info=True)

    @staticmethod
    def parked_session_ids(db_session: DBSession, environment_id: UUID) -> list[UUID]:
        """Sessions whose messages wait for this environment to come up."""
        return list(
            db_session.exec(
                select(Session.id).where(
                    Session.environment_id == environment_id,
                    Session.interaction_status == "pending_stream",
                )
            ).all()
        )

    @staticmethod
    def parked_sessions(
        db_session: DBSession, environment_id: UUID
    ) -> dict[UUID, int]:
        """The parked sessions with their number of pending messages."""
        rows = db_session.exec(
            select(Session.id, Session.pending_messages_count).where(
                Session.environment_id == environment_id,
                Session.interaction_status == "pending_stream",
            )
        ).all()
        return dict(rows)

    @staticmethod
    def has_active_session(db_session: DBSession, environment_id: UUID) -> bool:
        """Whether a session streams on this environment or waits for it."""
        return (
            db_session.exec(
                select(Session.id)
                .where(
                    Session.environment_id == environment_id,
                    Session.interaction_status.in_(("running", "pending_stream")),
                )
                .limit(1)
            ).first()
            is not None
        )

    @staticmethod
    def resume_parked_sessions(db_session: DBSession, environment_id: UUID) -> None:
        """Process the pending messages of the environment's parked sessions.

        ``initiate_stream`` starts the environment first if it is not running.
        """
        session_ids = SessionService.parked_session_ids(db_session, environment_id)
        logger.info(f"Found {len(session_ids)} sessions with pending_stream for environment {environment_id}")

        # NOTE: We call initiate_stream as a coroutine but don't await it directly
        # because it creates background tasks. Awaiting would cause task cancellation.
        for session_id in session_ids:
            try:
                # Create a task for initiate_stream to prevent parent context cancellation
                create_task_with_error_logging(
                    SessionService.initiate_stream(
                        session_id=session_id,
                        get_fresh_db_session=create_session
                    ),
                    task_name=f"initiate_stream_{session_id}"
                )
                logger.info(f"Initiated stream for session {session_id}")
            except Exception as e:
                logger.error(f"Error initiating stream for session {session_id}: {e}", exc_info=True)

    @staticmethod
    async def unpark_sessions(db_session: DBSession, parked: dict[UUID, int]) -> None:
        """Set those of the sessions idle that are still parked, and tell the UI.

        Their messages stay pending and go out with the session's next message.
        ``parked`` is an earlier ``parked_sessions``; a session that got another
        message since then stays parked.
        """
        sessions = db_session.exec(
            select(Session).where(
                Session.id.in_(parked),
                Session.interaction_status == "pending_stream",
            )
        ).all()
        unparked = []
        for session in sessions:
            if session.pending_messages_count > parked[session.id]:
                continue
            session.interaction_status = ""
            session.streaming_started_at = None
            session.updated_at = datetime.now(UTC)
            db_session.add(session)
            unparked.append((session.id, session.user_id))
        db_session.commit()
        for session_id, user_id in unparked:
            await SessionService.emit_interaction_status_cleared(session_id, user_id)

    @staticmethod
    def set_session_metadata_flag(
        db_session: DBSession,
        session_id: UUID,
        key: str,
        value: Any,
    ) -> None:
        """Set a single key in ``session.session_metadata`` and commit.

        Fetches the session, merges the key into ``session_metadata``, adds and
        commits the row.  A no-op when the session does not exist.

        Args:
            db_session: Active database session.
            session_id: UUID of the session to update.
            key: Metadata key to set.
            value: Value to store.
        """
        session = db_session.get(Session, session_id)
        if session is None:
            return
        meta: dict[str, Any] = dict(session.session_metadata or {})
        meta[key] = value
        session.session_metadata = meta
        db_session.add(session)
        db_session.commit()
