"""
A2A Request Handler - handles A2A JSON-RPC requests.

This module bridges A2A protocol requests to internal services,
handling message send/stream, task get/cancel operations.

All data access is done through the service layer (SessionService, MessageService)
rather than direct database queries.

Hook protocol
-------------

The handler exposes hook methods that subclasses override to customize
access-control and session-stamping behavior. The shared body of each
dispatch method (``handle_message_send``, ``handle_message_stream``,
``handle_tasks_get``, ``handle_tasks_list``, ``handle_tasks_cancel``) lives
here and calls into those hooks:

  * ``_parse_session_scope(task_id)`` — parse + scope-check an existing
    session id, or return ``None`` for new sessions.
  * ``_authorize_existing_session(session)`` — guard tasks/get &
    tasks/cancel against out-of-scope sessions.
  * ``_stamp_new_session(session_id)`` — post-create hook (no-op by
    default). Subclasses override to write fields that don't fit the
    whitelisted ``extra_session_kwargs`` ChannelIngestionService accepts.
  * ``_integration_type_for_new_session()`` — passed to
    ``ChannelIngestionService.ingest_inbound_message`` (``"a2a"``
    fallback by default).
  * ``_session_access_token_id()`` — A2A-token id to thread through
    ``ChannelIngestionService`` (powers both new-session lineage and
    command context).
  * ``_task_list_access_token_filter()`` — DB-level filter for tasks/list.
  * ``_task_list_filter(session)`` — in-memory filter for tasks/list.
  * ``_wrap_env_error(exc)`` — shape env-readiness errors for the caller.
  * ``_stream_scope_error(exc, request_id)`` — optionally surface scope
    violations as inline SSE errors (default: ``None`` → propagate).

The default hook implementations enforce A2A-access-token scope — the
core ``/api/v1/a2a/...`` surface instantiates this class directly.
``ExternalA2AContextHandler`` overrides them for the three-target-type
``/api/v1/external/a2a/...`` surface.
"""
import asyncio
import json
import logging
from typing import AsyncIterator, Any, Callable, Optional
from uuid import UUID
from datetime import UTC, datetime

from sqlmodel import Session as DbSession

from a2a.types import (
    Task,
    TaskState,
    TaskStatus,
    Message,
    Part,
    TextPart,
    DataPart,
)

from app.models import (
    Agent,
    Session as ChatSession,
    A2ATokenPayload,
    ChannelAccessPolicy,
    SessionSender,
)
from app.models.environments.environment import AgentEnvironment
from app.services.bundles.install_gate_dispatcher import InstallGateDispatcher
from app.services.sessions.session_service import SessionService
from app.services.sessions.channel_ingestion_service import ChannelIngestionService
from app.services.a2a.a2a_event_mapper import (
    A2AEventMapper,
    is_final_task_state,
)
from app.services.a2a.a2a_task_store import DatabaseTaskStore
from app.services.a2a.access_token_service import AccessTokenService
from app.services.dashboards import dashboard_context

logger = logging.getLogger(__name__)

# Longest client ``messageId`` kept for dedupe; longer ids are ignored.
CLIENT_MESSAGE_ID_MAX_LENGTH = 255
#: ``configuration.mode`` values a new A2A session honours (OQ1 = A).
SESSION_MODES = frozenset({"building", "conversation"})


class A2ARequestError(ValueError):
    """A message request refused with a JSON-RPC error code (both A2A surfaces)."""

    def __init__(self, message: str, jsonrpc_code: int) -> None:
        super().__init__(message)
        self.message = message
        self.jsonrpc_code = jsonrpc_code


class A2ARequestHandler:
    """
    Handles A2A JSON-RPC requests by delegating to internal services.

    Subclass this handler to customize access-control and session-stamping
    via the hook methods listed at the top of this module.
    """

    log_prefix: str = "[A2A]"

    def __init__(
        self,
        agent: Agent,
        environment: AgentEnvironment,
        user_id: UUID,
        get_db_session: Callable[[], DbSession],
        a2a_token_payload: Optional[A2ATokenPayload] = None,
        access_token_id: Optional[UUID] = None,
        backend_base_url: str = "",
    ):
        """
        Initialize the request handler.

        Args:
            agent: The Agent model instance
            environment: The agent's active environment
            user_id: The authenticated user's ID
            get_db_session: Callable that returns a fresh database session
            a2a_token_payload: Optional A2A token payload (if using access token auth)
            access_token_id: Optional access token ID (if using access token auth)
            backend_base_url: Backend base URL for generating public links
        """
        self.agent = agent
        self.environment = environment
        self.user_id = user_id
        self.get_db_session = get_db_session
        self.task_store = DatabaseTaskStore(get_db_session)
        self.a2a_token_payload = a2a_token_payload
        self.access_token_id = access_token_id
        self.backend_base_url = backend_base_url
        # ``configuration.mode`` of the request being handled (set per call).
        self._requested_mode: str | None = None

    # ------------------------------------------------------------------
    # Hook methods — subclasses override to customize access control
    # ------------------------------------------------------------------

    def _parse_session_scope(self, task_id: str | None) -> UUID | None:
        """Parse a task_id string to a session UUID, enforcing scope rules.

        Default behavior (A2A-token scope):
        - Returns ``None`` for falsy or non-UUID task ids (new session will
          be created).
        - When an A2A token is in use, raises ``ValueError`` with "scope" in
          the message if the session's ``access_token_id`` is outside the
          token's scope.

        Subclasses override to raise domain-specific exceptions for
        scope-violation cases (e.g. ``TaskScopeViolationError``).
        """
        if not task_id:
            return None
        try:
            session_id = UUID(task_id)
        except (ValueError, TypeError):
            return None

        if self.a2a_token_payload:
            with self.get_db_session() as db:
                session = SessionService.get_session(db, session_id)
                if session is not None and not AccessTokenService.can_access_session(
                    self.a2a_token_payload, session.access_token_id
                ):
                    raise ValueError(
                        "Access token scope does not allow access to this session"
                    )
        return session_id

    def _authorize_existing_session(self, session: ChatSession) -> None:
        """Guard tasks/get & tasks/cancel against out-of-scope sessions.

        Default: enforce A2A-token scope. Raises ``ValueError`` on denial.
        """
        if self.a2a_token_payload:
            if not AccessTokenService.can_access_session(
                self.a2a_token_payload, session.access_token_id
            ):
                raise ValueError(
                    "Access token scope does not allow access to this task"
                )

    def _stamp_new_session(self, session_id: UUID) -> None:
        """Post-create hook for a newly created session.

        Default: no-op. Subclasses override to write ``caller_id``,
        ``session_metadata``, and other bookkeeping fields that don't fit
        the whitelisted create-time kwargs forwarded via
        ``extra_session_kwargs`` (see ``ExternalA2AContextHandler``).
        """
        return None

    def _acting_user_id(self) -> UUID | None:
        """The authenticated user behind the message (see ``run_gate``).

        Default: ``None`` — an A2A access token proves no user.
        """
        return None

    def _integration_type_for_new_session(self) -> str | None:
        """``integration_type`` to pass to ``SessionService.send_session_message``.

        Default: ``None`` — core A2A sessions inherit the default.
        """
        return None

    def _extra_session_kwargs(self) -> dict[str, Any] | None:
        """Hook for subclasses to contribute additional session-creation kwargs.

        Returned dict is merged into ``extra_session_kwargs`` passed to
        ``ChannelIngestionService`` on both message/send and message/stream;
        it applies to a new session only. Default: the request's
        ``configuration.mode`` when it is ``building`` or ``conversation``
        (the route has already checked it against an A2A token's allowed
        modes); otherwise ``None`` and the session is ``conversation``.
        ``ExternalA2AContextHandler`` overrides this to thread
        ``session_owner_id`` through (the External surface owns sessions
        under non-owner users for ``external`` / ``identity_mcp`` target
        types). It also honours ``mode`` (building is refused up front for
        ``identity`` targets and role-checked for ``agent`` targets).
        """
        if self._requested_mode in SESSION_MODES:
            return {"mode": self._requested_mode}
        return None

    def _remember_requested_mode(self, params: dict[str, Any]) -> None:
        config = params.get("configuration") or {}
        mode = config.get("mode") if isinstance(config, dict) else None
        self._requested_mode = mode if isinstance(mode, str) else None

    def _session_access_token_id(self) -> Optional[UUID]:
        """``access_token_id`` to pass into ``send_session_message``.

        Used for two things by SessionService: (a) stamp on newly created
        sessions (A2A-token lineage) and (b) populate ``CommandContext`` so
        slash commands like ``/files`` can render A2A-token-signed links.

        Default returns the A2A access token id for the core A2A surface.
        The external surface returns ``None`` (no A2A tokens involved).
        """
        return self.access_token_id

    def _task_list_access_token_filter(self) -> Optional[UUID]:
        """DB-level ``access_token_id`` filter for ``list_environment_sessions``.

        Default: when an A2A token is in use without general scope, filter
        by this token's id so LIMITED scope tokens only see their own
        sessions. Returns ``None`` otherwise (no DB filter).
        """
        if self.a2a_token_payload and self.access_token_id:
            if not AccessTokenService.has_general_scope(self.a2a_token_payload):
                return self.access_token_id
        return None

    def _task_list_filter(self, session: ChatSession) -> bool:
        """In-memory filter for tasks/list results. Default: include all."""
        return True

    def _wrap_env_error(self, exc: Exception) -> Exception:
        """Convert env-readiness errors to the caller's preferred exception type.

        Default: ``ValueError("Environment error: ...")``. Subclasses can
        swap in domain exceptions (e.g. ``NoActiveEnvironmentError``).
        """
        return ValueError(f"Environment error: {str(exc)}")

    def _stream_scope_error(
        self, exc: Exception, request_id: Any
    ) -> Optional[str]:
        """Optionally render a scope-violation exception as an inline SSE error.

        Default: an ``A2ARequestError`` becomes an SSE error; anything else
        returns ``None`` and propagates out of the async generator. Subclasses
        can return a formatted SSE string to keep the stream well-formed instead.
        """
        if isinstance(exc, A2ARequestError):
            return self._format_sse_error(request_id, exc.jsonrpc_code, exc.message)
        return None

    def _check_message_session(
        self, thread_key: UUID | None, message_data: dict[str, Any]
    ) -> str | None:
        """Checks on the session a message resumes; returns its dashboard context.

        - A resumed session must be this agent's (the task id names a session
          of another agent: ``-32001``).
        - ``message.metadata.cinna_dashboard_context`` follows the messages
          route: dropped silently unless the session has a ``dashboard_id``
          (a new session never has one), else sanitised, a bad one refused
          with ``-32602``. Returns the text to store, or ``None``.
        """
        if thread_key is None:
            return None
        raw = dashboard_context.from_a2a_metadata(message_data.get("metadata"))
        with self.get_db_session() as db:
            session = SessionService.get_session(db, thread_key)
            if session is None:
                return None  # resolve reports (or replaces) a missing session
            if session.agent_id is not None:
                belongs = session.agent_id == self.agent.id
            else:
                belongs = session.environment_id == self.environment.id
            if not belongs:
                raise A2ARequestError("Task does not belong to this agent", -32001)
            has_dashboard = session.dashboard_id is not None
        if raw is None or not has_dashboard:
            return None
        try:
            return dashboard_context.sanitize(raw)
        except dashboard_context.DashboardContextError as e:
            raise A2ARequestError(str(e), -32602) from None

    # ------------------------------------------------------------------
    # Shared dispatch methods
    # ------------------------------------------------------------------

    async def handle_message_send(
        self,
        params: dict[str, Any],
    ) -> Task:
        """
        Handle message/send request (non-streaming).

        Creates session if needed, sends message, waits for completion,
        and returns the task.
        """
        message_data = params.get("message", {})
        config = params.get("configuration", {})
        self._remember_requested_mode(params)

        content = self._extract_text_from_parts(message_data.get("parts", []))
        file_ids = self._extract_file_ids_from_message(message_data)
        client_message_id = self._extract_client_message_id(message_data)

        task_id = message_data.get("taskId") or message_data.get("task_id")
        thread_key = self._parse_session_scope(task_id)
        safe_dashboard_context = self._check_message_session(thread_key, message_data)

        # For existing sessions, ensure environment is ready before sending
        # (For new sessions, we check after creation)
        if thread_key is not None:
            try:
                await SessionService.ensure_environment_ready_for_streaming(
                    session_id=thread_key,
                    get_fresh_db_session=self.get_db_session,
                    timeout_seconds=120,
                )
                logger.info(
                    "%s environment is ready for message/send (existing session)",
                    self.log_prefix,
                )
            except (ValueError, RuntimeError) as e:
                logger.error(
                    "%s environment not ready for message/send: %s",
                    self.log_prefix, e,
                )
                raise self._wrap_env_error(e)

        # Install readiness gate (plan §6.2 — A2A rendering). When the
        # install isn't ready, synthesise a ``completed`` Task carrying
        # the gate's user_message plus a structured data part so callers
        # don't poll forever and can react programmatically. A2A does
        # not create a Session on gate-block (no anchor exists yet);
        # existing sessions are stamped so the next inbound message
        # creates a fresh task instead of reattaching to this synthetic one.
        with self.get_db_session() as gate_db:
            gate_result = InstallGateDispatcher.check(gate_db, self.agent)

        if gate_result is not None:
            logger.info(
                "%s install readiness gate blocking agent %s (status=%s, %d missing)",
                self.log_prefix, self.agent.id, gate_result.status, len(gate_result.missing),
            )

            if thread_key is not None:
                try:
                    with self.get_db_session() as db:
                        existing = SessionService.get_session(db, thread_key)
                        if existing is not None:
                            metadata = dict(existing.session_metadata or {})
                            metadata["a2a_setup_required_terminated"] = True
                            existing.session_metadata = metadata
                            db.add(existing)
                            db.commit()
                except Exception as e:  # pragma: no cover — diagnostic-only
                    logger.warning(
                        "%s failed to stamp session_metadata after gate trip: %s",
                        self.log_prefix, e,
                    )

            await InstallGateDispatcher.emit_events(
                agent=self.agent,
                gate_result=gate_result,
                channel="a2a",
                session_id=thread_key,
            )

            synthetic_id = str(thread_key) if thread_key is not None else str(self.agent.id)
            return Task(
                id=synthetic_id,
                contextId=synthetic_id,
                status=TaskStatus(
                    state=TaskState.completed,
                    timestamp=datetime.now(UTC).isoformat() + "Z",
                    message=Message(
                        messageId="setup_required",
                        role="agent",
                        parts=[
                            Part(root=TextPart(text=gate_result.user_message)),
                            Part(root=DataPart(
                                data=InstallGateDispatcher.build_a2a_data_payload(gate_result),
                            )),
                        ],
                    ),
                ),
            )

        # Drop the message + kick streaming via ChannelIngestionService.
        token_id = self._session_access_token_id()
        extra_kwargs: dict[str, Any] = {}
        if token_id:
            extra_kwargs["access_token_id"] = token_id
        if hook_kwargs := self._extra_session_kwargs():
            extra_kwargs.update(hook_kwargs)
        with self.get_db_session() as ingest_db:
            ingestion = await ChannelIngestionService.ingest_inbound_message(
                db=ingest_db,
                agent=self.agent,
                sender=SessionSender.from_a2a(token_id, self.user_id),
                thread_key=thread_key,
                content=content,
                file_ids=file_ids,
                integration_type=self._integration_type_for_new_session() or "a2a",
                access_policy=ChannelAccessPolicy(
                    expected_owner_id=self.agent.owner_id,
                    require_access_token_scope=self.a2a_token_payload,
                ),
                get_fresh_db_session=self.get_db_session,
                backend_base_url=self.backend_base_url,
                extra_session_kwargs=extra_kwargs or None,
                client_message_id=client_message_id,
                dashboard_context=safe_dashboard_context,
                acting_user_id=self._acting_user_id(),
            )

        if ingestion.action == "error":
            raise ValueError(ingestion.message or "Unknown error")

        session_id = ingestion.session.id
        is_new_session = ingestion.is_new_session

        # Subclass post-create stamping hook (no-op by default).
        if is_new_session:
            self._stamp_new_session(session_id)

        # Handle command results - return immediately with completed task.
        if ingestion.action == "command_executed":
            return Task(
                id=str(session_id),
                contextId=str(session_id),
                status=TaskStatus(
                    state=TaskState.completed,
                    timestamp=datetime.now(UTC).isoformat() + "Z",
                    message=Message(
                        messageId="cmd_response",
                        role="agent",
                        parts=[Part(root=TextPart(text=ingestion.message or ""))],
                    ),
                ),
            )

        # For new sessions whose stream did not kick (env not yet running),
        # ensure environment is ready and re-initiate streaming. Mirrors the
        # pre-migration handling for `pending` / `message_created` actions.
        action = ingestion.action
        is_duplicate = action == "duplicate"
        # The messages this send is responsible for, for the failure flag below.
        own_max_sequence = self.task_store.get_max_user_sequence(session_id)
        if is_duplicate:
            # A resend of a stored message runs nothing new. A still-pending
            # message with no turn in flight was never delivered: re-drive it
            # (the drive below). Either way, wait on the turn like a fresh send.
            redrive = ingestion.duplicate_pending and not self.task_store.is_turn_in_flight(session_id)
            if redrive and ingestion.message_id is not None:
                self.task_store.clear_delivery_failed(ingestion.message_id)
            action = "pending" if redrive else "streaming"
        if action in ("pending", "message_created"):
            try:
                await SessionService.ensure_environment_ready_for_streaming(
                    session_id=session_id,
                    get_fresh_db_session=self.get_db_session,
                    timeout_seconds=120,
                )
                result = await SessionService.initiate_stream(
                    session_id=session_id,
                    get_fresh_db_session=self.get_db_session,
                )
                action = result.get("action")
            except (ValueError, RuntimeError) as e:
                logger.error(
                    "%s environment not ready for message/send: %s",
                    self.log_prefix, e,
                )
                # Same as the stream path: the undelivered rows must not keep
                # tasks/get at "working"; they stay pending for the next turn.
                self.task_store.flag_pending_delivery_failed(session_id, own_max_sequence)
                raise self._wrap_env_error(e)

        # Wait for completion if streaming started
        if action == "streaming" or is_duplicate:
            max_wait = 300  # 5 minutes
            poll_interval = 1
            elapsed = 0

            while elapsed < max_wait:
                if is_duplicate:
                    # Track the turn the duplicate opened, never a newer one.
                    state = self.task_store.get_turn_state(session_id, ingestion.message_id)
                else:
                    state = self.task_store.get_state(str(session_id))
                if state is not None and is_final_task_state(state):
                    task = self.task_store.get(str(session_id))
                    if task:
                        return task
                await asyncio.sleep(poll_interval)
                elapsed += poll_interval

        # Return final task state
        history_length = config.get("historyLength", config.get("history_length", 10))
        task = self.task_store.get_task_with_limited_history(str(session_id), history_length)
        if not task:
            task = Task(
                id=str(session_id),
                contextId=str(session_id),
                status=TaskStatus(
                    state=TaskState.completed,
                    timestamp=datetime.now(UTC).isoformat() + "Z",
                ),
            )
        return task

    async def handle_message_stream(
        self,
        params: dict[str, Any],
        request_id: Any,
    ) -> AsyncIterator[str]:
        """
        Handle message/stream request (SSE streaming).

        Creates session if needed, sends message, and yields A2A-formatted
        SSE events.  Delegates the core streaming pipeline to
        ``SessionStreamProcessor`` with an ``A2AStreamEventHandler``.
        """
        from app.services.sessions.stream_processor import (
            LockedTurnRunner,
            SessionStreamProcessor,
        )
        from app.services.sessions.stream_event_handlers import A2AStreamEventHandler

        self._remember_requested_mode(params)
        message_data = params.get("message", {})
        content = self._extract_text_from_parts(message_data.get("parts", []))
        file_ids = self._extract_file_ids_from_message(message_data)
        client_message_id = self._extract_client_message_id(message_data)

        task_id = message_data.get("taskId") or message_data.get("task_id")
        try:
            thread_key = self._parse_session_scope(task_id)
            safe_dashboard_context = self._check_message_session(thread_key, message_data)
        except Exception as e:
            sse = self._stream_scope_error(e, request_id)
            if sse is not None:
                yield sse
                return
            raise

        # Use the lower-level service helpers — SessionStreamProcessor (below)
        # owns the stream kick, so `ingest_inbound_message` (which always
        # kicks streaming) would double-fire here.
        token_id = self._session_access_token_id()
        sender = SessionSender.from_a2a(token_id, self.user_id)
        access_policy = ChannelAccessPolicy(
            expected_owner_id=self.agent.owner_id,
            require_access_token_scope=self.a2a_token_payload,
        )
        extra_kwargs: dict[str, Any] = {}
        if token_id:
            extra_kwargs["access_token_id"] = token_id
        if hook_kwargs := self._extra_session_kwargs():
            extra_kwargs.update(hook_kwargs)
        try:
            with self.get_db_session() as resolve_db:
                ChannelIngestionService.assert_access(
                    db=resolve_db,
                    agent=self.agent,
                    sender=sender,
                    policy=access_policy,
                )
                session_obj, is_new_session = ChannelIngestionService.resolve_or_create_session(
                    db=resolve_db,
                    agent=self.agent,
                    sender=sender,
                    thread_key=thread_key,
                    integration_type=self._integration_type_for_new_session() or "a2a",
                    extra_session_kwargs=extra_kwargs or None,
                )
                session_id = session_obj.id
        except (PermissionError, ValueError, RuntimeError) as e:
            yield self._format_sse_error(request_id, -32001, str(e))
            return

        # Subclass post-create stamping hook (no-op by default).
        if is_new_session:
            self._stamp_new_session(session_id)

        # Drop the user message without initiating background streaming;
        # SessionStreamProcessor (below) kicks the agent stream and we
        # forward chunks as SSE events to the caller.
        result = await SessionService.send_session_message(
            session_id=session_id,
            user_id=session_obj.user_id,
            content=content,
            file_ids=file_ids,
            answers_to_message_id=None,
            get_fresh_db_session=self.get_db_session,
            initiate_streaming=False,
            agent_id=None,
            access_token_id=token_id,
            integration_type=None,
            backend_base_url=self.backend_base_url,
            client_message_id=client_message_id,
            dashboard_context=safe_dashboard_context,
            acting_user_id=self._acting_user_id(),
        )

        if result["action"] == "error":
            yield self._format_sse_error(request_id, -32001, result["message"])
            return

        # Handle command results - yield completed status and return
        if result["action"] == "command_executed":
            cmd_session_id = result.get("session_id", session_id)
            task_id_str = str(cmd_session_id)

            # If the sync command triggered an env wakeup inside
            # ``send_session_message``, surface the same activation notice the
            # streaming path emits below so A2A clients get UX parity with
            # /run:<name> and LLM messages. The flag is set by the Phase 1.5
            # gate in session_service; we don't need to re-snapshot env
            # status here.
            if result.get("env_wake_initiated"):
                activation_event = A2AEventMapper.create_notice_event(
                    task_id=task_id_str,
                    context_id=task_id_str,
                    message="Starting up the agent environment, this may take a moment...",
                )
                yield self._format_sse_event(request_id, activation_event)

            # The inbound message text (``content``) for a synchronous
            # platform slash command is the verbatim invocation string
            # (e.g. "/files"). Forward it so A2A clients can render a
            # command-styled header even on the response branch.
            command_invocation = content.strip() if isinstance(content, str) else None
            completed_event = A2AEventMapper.create_command_result_event(
                task_id=task_id_str,
                context_id=task_id_str,
                message=result.get("message", ""),
                command_invocation=command_invocation,
            )
            yield self._format_sse_event(request_id, completed_event)
            return

        # Get the session_id from result (may be newly created)
        session_id = result.get("session_id", session_id)

        task_id_str = str(session_id)
        context_id_str = str(session_id)

        # A resend of a stored message. Still pending → fall through: the
        # locked runner below collects the stored row, no new row is written.
        # Otherwise report the state of the turn it opened and stop. For a
        # resend of a send that is still being stored (in-flight claim, no
        # message id yet) this is a non-final "working"; the client polls
        # tasks/get for the outcome (plan §9 R10).
        if result["action"] == "duplicate" and not result.get("pending"):
            turn_state = self.task_store.get_turn_state(
                session_id, result.get("message_id")
            ) or TaskState.completed
            turn_event = A2AEventMapper.create_status_update(
                task_id=task_id_str,
                context_id=context_id_str,
                state=turn_state,
                final=is_final_task_state(turn_state),
            )
            yield self._format_sse_event(request_id, turn_event)
            return

        # Yield initial working status
        initial_event = A2AEventMapper.create_status_update(
            task_id=task_id_str,
            context_id=context_id_str,
            state=TaskState.working,
            final=False,
        )
        yield self._format_sse_event(request_id, initial_event)

        # Notify client if environment needs activation
        env_status = self.environment.status
        if env_status in ["suspended", "activating", "starting"]:
            logger.info(
                "%s environment %s status is '%s', notifying client...",
                self.log_prefix, self.environment.id, env_status,
            )
            activation_event = A2AEventMapper.create_notice_event(
                task_id=task_id_str,
                context_id=context_id_str,
                message="Starting up the agent environment, this may take a moment...",
            )
            yield self._format_sse_event(request_id, activation_event)

        # Delegate streaming to the unified processor. The handler owns
        # the producer/consumer plumbing (queue, background task,
        # cancellation) so we can yield A2A SSE events to the client in
        # the same chunked cadence we receive them from the agent-env,
        # rather than buffering everything until the stream finishes.
        handler = A2AStreamEventHandler(
            task_id=task_id_str,
            context_id=context_id_str,
            request_id=request_id,
            format_sse_event=self._format_sse_event,
        )

        processor = SessionStreamProcessor(
            session_id=session_id,
            get_fresh_db_session=self.get_db_session,
            event_handler=handler,
            use_session_lock=False,
            ensure_env_ready=True,
            env_timeout_seconds=120,
            log_prefix=self.log_prefix,
        )

        async def _final_if_silent() -> None:
            # Runs inside the session lock after teardown. The lock (and any
            # pending row a queued turn will collect) belongs to us or to the
            # next turn, not to this one, so the in-flight signals are ignored:
            # input_required / failed / canceled are reported as such, and any
            # other non-final state means "done".
            # Known gap (plan §9 R9): this reads the session's state, not the
            # batch's. A message batched into an earlier turn that was
            # aborted / canceled can be reported "completed" here when that
            # turn's agent row is no longer the current turn's.
            state = self.task_store.get_state(task_id_str, ignore_turn_in_flight=True)
            if state is None or not is_final_task_state(state):
                state = TaskState.completed
            await handler.emit_final_state(state)

        # Rows up to here belong to this turn; later ones to turns queued
        # behind it, which must not be flagged if this one fails.
        own_max_sequence = await asyncio.to_thread(
            self.task_store.get_max_user_sequence, session_id,
        )

        async def _flag_undelivered() -> None:
            # The turn failed (e.g. environment never ready) and the SSE got
            # "failed"; rows it never collected must not keep tasks/get at
            # "working". They stay pending for the next turn.
            await asyncio.to_thread(
                self.task_store.flag_pending_delivery_failed, session_id, own_max_sequence,
            )

        # The turn runs detached from this SSE connection and waits its turn
        # on the per-session lock. The "working" event above is yielded before
        # the lock is taken, so a queued message is acknowledged immediately.
        runner = LockedTurnRunner(
            processor=processor,
            session_id=session_id,
            teardown_reason="a2a stream teardown",
            after_teardown=_final_if_silent,
            after_failure=_flag_undelivered,
        )

        async for sse_event in handler.stream(runner):
            yield sse_event

    async def handle_tasks_get(self, params: dict[str, Any]) -> Task | None:
        """
        Handle tasks/get request.

        Returns the task or ``None`` if not found. Scope enforcement goes
        through ``_authorize_existing_session`` (which raises on denial).
        """
        task_id = params.get("id")
        if not task_id:
            return None

        try:
            session_uuid = UUID(task_id)
        except (ValueError, TypeError):
            return None

        with self.get_db_session() as db:
            session = SessionService.get_session(db, session_uuid)
            if session is None:
                return None
            self._authorize_existing_session(session)

        return await self._load_task(session_uuid, params)

    async def _load_task(self, session_id: UUID, params: dict[str, Any]) -> Task | None:
        """The task as ``tasks/get`` reports it (history merged with the live stream)."""
        from app.services.sessions.active_streaming_manager import active_streaming_manager

        live_stream = await active_streaming_manager.get_stream_events(session_id)
        history_length = params.get("historyLength", params.get("history_length", 10))
        return self.task_store.get_task_with_limited_history(
            str(session_id), history_length, live_stream=live_stream,
        )

    async def handle_tasks_list(self, params: dict[str, Any]) -> list[Task]:
        """
        Handle tasks/list request.

        Lists tasks (sessions) for the agent, optionally filtered via
        ``_task_list_access_token_filter`` (DB-level) and ``_task_list_filter``
        (in-memory).

        Note: This is a custom extension to the A2A protocol.
        """
        limit = min(params.get("limit", 20), 100)
        offset = params.get("offset", 0)

        tasks: list[Task] = []

        with self.get_db_session() as db:
            access_token_filter = self._task_list_access_token_filter()
            sessions = SessionService.list_environment_sessions(
                db_session=db,
                environment_id=self.environment.id,
                limit=limit,
                offset=offset,
                access_token_id=access_token_filter,
            )

            for session in sessions:
                if not self._task_list_filter(session):
                    continue
                task = self.task_store.get_task_with_limited_history(str(session.id), 0)
                if task:
                    tasks.append(task)

        return tasks

    async def handle_tasks_cancel(self, params: dict[str, Any]) -> Task:
        """
        Handle tasks/cancel request.

        Goes through ``MessageService.interrupt_stream`` (the same path
        the UI interrupt button uses) so the interrupt is *actually
        forwarded to the agent-env* via HTTP, not just flagged on the
        backend. Without this, cancels would be silently no-ops whenever
        the external_session_id was already known at cancel time.

        Returns the Task as ``tasks/get`` reports it after the interrupt: a
        stream that was just interrupted reads ``canceled`` even while the
        agent-env is still winding it down.

        Idempotency: per the A2A spec, cancelling a task that is no longer
        running is a best-effort no-op, not an error. If there is no
        active stream, this returns the task in its current state instead
        of raising — the caller's intent (stop the task) is already
        satisfied.

        Raises:
            ValueError: If task not found, doesn't belong to agent, or
                scope denies access (see ``_authorize_existing_session``).
        """
        from app.services.sessions.message_service import MessageService

        task_id = params.get("id")
        if not task_id:
            raise ValueError("Task ID is required")

        session_id = UUID(task_id)

        with self.get_db_session() as db:
            session = SessionService.get_session(db, session_id)
            if not session:
                raise ValueError("Task not found")
            if session.environment_id != self.environment.id:
                raise ValueError("Task does not belong to this agent")

            self._authorize_existing_session(session)

            try:
                await MessageService.interrupt_stream(
                    db_session=db,
                    session_id=session_id,
                    environment_id=self.environment.id,
                )
            except ValueError as exc:
                # "No active stream to interrupt" → idempotent success.
                # Anything else (e.g. "Environment not found") is a real
                # error and should propagate.
                if "No active stream to interrupt" not in str(exc):
                    raise

        task = await self._load_task(session_id, params)
        if task is None:
            raise ValueError("Task not found")
        return task

    # ------------------------------------------------------------------
    # Shared helpers (used by subclasses via inheritance)
    # ------------------------------------------------------------------

    def _extract_text_from_parts(self, parts: list[dict]) -> str:
        """
        Extract text content from A2A message parts.
        """
        text_parts = []
        for part in parts:
            # Handle both direct 'text' and nested 'root.text' structures
            if "text" in part:
                text_parts.append(part["text"])
            elif "kind" in part and part["kind"] == "text" and "text" in part:
                text_parts.append(part["text"])
            elif "root" in part and isinstance(part["root"], dict):
                root = part["root"]
                if "text" in root:
                    text_parts.append(root["text"])
        return "\n".join(text_parts)

    def _extract_client_message_id(self, message_data: dict[str, Any]) -> str | None:
        """The caller's ``messageId``, or None when absent, blank or too long.

        Blank ids never take part in dedupe.
        """
        raw = message_data.get("messageId") or message_data.get("message_id")
        if raw is None:
            return None
        if isinstance(raw, str):
            candidate = raw.strip()
            if candidate and len(candidate) <= CLIENT_MESSAGE_ID_MAX_LENGTH:
                return candidate
        logger.debug(
            "%s ignoring unusable client messageId (type=%s)",
            self.log_prefix, type(raw).__name__,
        )
        return None

    def _extract_file_ids_from_message(
        self, message_data: dict[str, Any]
    ) -> list[UUID] | None:
        """
        Extract attached file ids from an inbound A2A message's metadata.

        Clients (desktop / mobile) reference previously-uploaded files via the
        vendor-namespaced ``cinna_file_ids`` key on ``message.metadata`` — a list
        of file UUID strings. We parse them into UUIDs (skipping any malformed
        entries) so the standard session pipeline can attach + materialise them
        into the agent environment's uploads, exactly like the web message API's
        ``file_ids``. Returns ``None`` when none are present.
        """
        metadata = message_data.get("metadata")
        if not isinstance(metadata, dict):
            return None
        raw = metadata.get("cinna_file_ids")
        if not isinstance(raw, list) or not raw:
            return None
        file_ids: list[UUID] = []
        for value in raw:
            try:
                file_ids.append(value if isinstance(value, UUID) else UUID(str(value)))
            except (ValueError, TypeError):
                # Malformed entries are intentionally dropped (logged, not fatal)
                # so one bad id doesn't reject the whole message — unlike the web
                # API, which returns 422 on a malformed UUID.
                logger.warning(
                    "%s ignoring malformed cinna_file_ids entry: %r",
                    self.log_prefix, value,
                )
        return file_ids or None

    def _format_sse_event(self, request_id: Any, result: dict) -> str:
        """Format JSON-RPC result as SSE event."""
        response = {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": result,
        }
        return f"data: {json.dumps(response)}\n\n"

    def _format_sse_error(self, request_id: Any, code: int, message: str) -> str:
        """Format JSON-RPC error as SSE event."""
        response = {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": code, "message": message},
        }
        return f"data: {json.dumps(response)}\n\n"
