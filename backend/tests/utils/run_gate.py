"""Watching the run gate (``app/services/agents/run_gate.py``) from a test.

Documented DB / service seam, like ``tests/utils/environment.py``: until the
GitHub token endpoint exists no API shows whether the gate is open, so a test
reads ``agent.outsider_ran_at`` and ``message.acting_user_id`` and asks
``run_gate`` itself.

``gate_probe`` replaces the agent's container with a stub that notes, **at the
moment it receives a message or a command**, whose lease is live, whether the
gate refuses and whether the outsider mark is already there. That moment is what
the gate is about: what holds only after the turn is too late.
"""
import asyncio
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

from sqlmodel import Session, col, select

from app.core import db as core_db
from app.core.config import settings
from app.models import Agent, SessionMessage, TaskTrigger
from app.models import Session as ChatSession
from app.services.agents import run_gate
from tests.stubs.agent_env_stub import (
    StubAgentEnvConnector,
    build_simple_response_events,
)
from tests.stubs.environment_adapter_stub import EnvironmentTestAdapter
from tests.utils.db_proxy import NonClosingSessionProxy

OWNER_RUN = "owner"
SOMEONE_ELSES_RUN = "someone_else"

_CHAT_CONNECTOR = "app.services.sessions.message_service.agent_env_connector"
_CONNECTOR = "app.services.environments.agent_env_connector.agent_env_connector"

# Entry points outside the agents domain that open their own sessions.
_CREATE_SESSION_TARGETS = [
    "app.api.routes.a2a.create_session",
    "app.api.routes.external_a2a.create_session",
    "app.mcp.tools.create_session",
    "app.services.app_mcp.app_mcp_request_handler.create_session",
]
# ... and those that build one on the engine: ``with Session(engine) as db``.
_ENGINE_SESSION_TARGETS = [
    "app.api.routes.webhooks.Session",
    "app.services.agents.agent_schedule_scheduler.DBSession",
    "app.services.agents.agent_webhook_service.DBSession",
    "app.services.tasks.task_trigger_service.DBSession",
]


@dataclass(frozen=True)
class ContainerCall:
    """What was true when the agent's container received something."""

    method: str
    #: Whose lease was live, and for which agent; None = no lease at all.
    lease: str | None
    agent_id: str
    #: ``run_gate.refusal`` for that agent; None = it would get a token.
    refusal: str | None
    #: ``agent.outsider_ran_at`` was set.
    marked: bool


@dataclass
class GateProbe:
    db: Session
    agent_id: str
    calls: list[ContainerCall] = field(default_factory=list)
    #: Every lease entered, in order: ``(whose, agent_id)``.
    leases: list[tuple[str, str]] = field(default_factory=list)
    #: Run once, while the container has the next message.
    during: Callable[[], None] | None = None
    connector: "ProbeConnector" = None  # type: ignore[assignment]
    _open: list[tuple[str, str]] = field(default_factory=list)

    def saw(self, method: str) -> None:
        lease, agent_id = self._open[-1] if self._open else (None, self.agent_id)
        self.calls.append(
            ContainerCall(
                method=method,
                lease=lease,
                agent_id=agent_id,
                refusal=gate_refusal(self.db, agent_id),
                marked=is_marked(self.db, agent_id),
            )
        )

    def clear(self) -> None:
        self.calls.clear()
        self.leases.clear()


class ProbeConnector(StubAgentEnvConnector):
    """The agent-env connector: answers every call, and tells the probe first."""

    def __init__(self, probe: GateProbe) -> None:
        super().__init__(response_text="ok")
        self.probe = probe
        self.exec_result = {"exit_code": 0, "stdout": "OK", "stderr": ""}

    async def stream_chat(self, base_url, auth_headers, payload):
        self.probe.saw("stream_chat")
        during, self.probe.during = self.probe.during, None
        if during is not None:
            during()
        self.stream_calls.append({"base_url": base_url, "payload": payload})
        for event in build_simple_response_events("ok"):
            yield event

    async def stream_command(self, base_url, auth_headers, exec_id, *args, **kwargs):
        self.probe.saw("stream_command")
        self.stream_command_calls.append({"exec_id": exec_id})
        yield {"type": "done", "content": "", "metadata": {"tool_id": exec_id, "exit_code": 0}}

    async def exec_command(self, *args, **kwargs):
        self.probe.saw("exec_command")
        return self.exec_result

    async def open_shell_websocket(self, *args, **kwargs):
        self.probe.saw("open_shell_websocket")
        raise RuntimeError("no container in tests")

    async def open_sync_websocket(self, *args, **kwargs):
        self.probe.saw("open_sync_websocket")
        raise RuntimeError("no container in tests")


@contextmanager
def gate_probe(db: Session, agent_id: str) -> Iterator[GateProbe]:
    """Every way into a container, stubbed and watched. Drain inside it."""
    probe = GateProbe(db, str(agent_id))
    probe.connector = ProbeConnector(probe)

    def watched_lease(real: Callable, whose: str) -> Callable:
        @contextmanager
        def lease(leased_agent_id: uuid.UUID) -> Iterator[None]:
            entry = (whose, str(leased_agent_id))
            with real(leased_agent_id):
                probe._open.append(entry)
                probe.leases.append(entry)
                try:
                    yield
                finally:
                    probe._open.remove(entry)

        return lease

    def watched_adapter_call(name: str) -> Callable:
        real = getattr(EnvironmentTestAdapter, name)

        async def call(self: EnvironmentTestAdapter, *args: Any, **kwargs: Any) -> Any:
            probe.saw(name)
            return await real(self, *args, **kwargs)

        return call

    def test_session(*_args: object, **_kwargs: object) -> NonClosingSessionProxy:
        return NonClosingSessionProxy(db)

    with ExitStack() as stack:
        for target in (_CHAT_CONNECTOR, _CONNECTOR):
            stack.enter_context(patch(target, probe.connector))
        for name in ("call_webapp_api", "proxy_agent_api"):
            stack.enter_context(
                patch.object(EnvironmentTestAdapter, name, watched_adapter_call(name))
            )
        stack.enter_context(
            patch.object(run_gate, "owner_run", watched_lease(run_gate.owner_run, OWNER_RUN))
        )
        stack.enter_context(
            patch.object(
                run_gate, "someone_else_run",
                watched_lease(run_gate.someone_else_run, SOMEONE_ELSES_RUN),
            )
        )
        for target in _CREATE_SESSION_TARGETS + _ENGINE_SESSION_TARGETS:
            stack.enter_context(patch(target, test_session))
        stack.enter_context(patch.object(settings, "MCP_SERVER_BASE_URL", "http://localhost:8000/mcp"))
        stack.enter_context(patch.object(settings, "ACP_SERVER_BASE_URL", "https://api.example.com/acp"))
        yield probe


# ── State ───────────────────────────────────────────────────────────────────


def reset_leases() -> None:
    """The leases are process-global."""
    run_gate._owner_runs.clear()
    run_gate._outsider_runs.clear()


def live_leases() -> dict[str, dict]:
    return {
        whose: dict(runs)
        for whose, runs in (
            (OWNER_RUN, run_gate._owner_runs), (SOMEONE_ELSES_RUN, run_gate._outsider_runs),
        )
        if runs
    }


def _agent(db: Session, agent_id: str | uuid.UUID) -> Agent:
    agent = db.get(Agent, uuid.UUID(str(agent_id)))
    assert agent is not None
    return agent


def marked_at(db: Session, agent_id: str):
    return run_gate._recorded_at(db, uuid.UUID(str(agent_id)))


def is_marked(db: Session, agent_id: str) -> bool:
    return marked_at(db, agent_id) is not None


def gate_refusal(db: Session, agent_id: str, *, in_owner_run: bool = False) -> str | None:
    """Why the agent would get no token now; ``in_owner_run`` as if its owner ran it."""
    agent = _agent(db, agent_id)
    if in_owner_run:
        with run_gate._lease(run_gate._owner_runs, agent.id):
            refusal = run_gate.refusal(db, agent)
    else:
        refusal = run_gate.refusal(db, agent)
    return refusal.value if refusal else None


def close_gate(agent_id: str) -> None:
    """Somebody else used the agent."""
    with run_gate.someone_else_run(uuid.UUID(str(agent_id))):
        pass


def allow_again(db: Session, agent_id: str) -> bool:
    return run_gate.allow_again(db, _agent(db, agent_id))


def set_marked_at(db: Session, agent_id: str, value) -> None:
    run_gate._set_recorded_at(db, uuid.UUID(str(agent_id)), value)


def user_messages(
    db: Session, agent_id: str, session_id: str | None = None
) -> list[tuple[str, str | None]]:
    """``(content, acting_user_id)`` of the user messages an agent was sent."""
    query = (
        select(SessionMessage.content, SessionMessage.acting_user_id)
        .join(ChatSession, col(ChatSession.id) == SessionMessage.session_id)
        .where(ChatSession.agent_id == uuid.UUID(str(agent_id)), SessionMessage.role == "user")
        .order_by(col(SessionMessage.timestamp), col(SessionMessage.sequence_number))
    )
    if session_id is not None:
        query = query.where(ChatSession.id == uuid.UUID(str(session_id)))
    return [(content, str(user) if user else None) for content, user in db.exec(query).all()]


def stamps(db: Session, agent_id: str, session_id: str | None = None) -> list[str | None]:
    return [user for _content, user in user_messages(db, agent_id, session_id)]


# ── Entry points without an HTTP surface ────────────────────────────────────


def fire_time_trigger(db: Session, task_id: str, owner_id: str) -> None:
    """A due exact-date trigger of ``task_id``, and the poller (no API, TESTING-gated).

    The row is written here because ``POST /tasks/{id}/triggers/exact-date``
    raises on every valid time zone (naive compared with aware).
    """
    from app.services.tasks.task_trigger_service import TaskTriggerService

    db.add(
        TaskTrigger(
            task_id=uuid.UUID(task_id), owner_id=uuid.UUID(owner_id), type="exact_date",
            name="Due", execute_at=datetime.now(UTC) - timedelta(minutes=1),
        )
    )
    db.commit()
    asyncio.run(TaskTriggerService.poll_due_triggers())


def send_over_mcp(connector_id: str, message: str) -> str:
    """The MCP connector's ``send_message`` tool, below the protocol."""
    from app.mcp.server import mcp_connector_id_var, mcp_session_id_var
    from app.mcp.tools import handle_send_message

    async def run() -> str:
        connector = mcp_connector_id_var.set(connector_id)
        session = mcp_session_id_var.set(None)
        try:
            return await handle_send_message(message, context_id="")
        finally:
            mcp_connector_id_var.reset(connector)
            mcp_session_id_var.reset(session)

    return asyncio.run(run())


def send_over_app_mcp(user_id: str, agent_id: str, message: str) -> str:
    """App MCP's ``send_message`` by ``user_id``, already routed to ``agent_id``."""
    from app.services.app_mcp.app_mcp_request_handler import AppMCPRequestHandler
    from app.services.app_mcp.app_mcp_routing_service import RoutingResult

    routed = RoutingResult(
        agent_id=uuid.UUID(agent_id), agent_name="Routed", session_mode="conversation",
        source="owned", match_method="only_one",
    )
    with (
        patch(
            "app.services.app_mcp.app_mcp_request_handler.AppMCPRoutingService.route_message",
            return_value=routed,
        ),
        # Only the session's title.
        patch(
            "app.services.app_mcp.app_mcp_request_handler.create_task_with_error_logging",
            lambda coro, *_args, **_kwargs: coro.close(),
        ),
    ):
        return asyncio.run(
            AppMCPRequestHandler.handle_send_message(
                user_id=uuid.UUID(user_id), message=message, context_id=None, mcp_ctx=None
            )
        )


def write_channel_message_with_files(db: Session, session_id: str, acting_user_id: str) -> None:
    """The write a channel message with files takes; no stamping caller reaches it."""
    from app.services.sessions.message_service import MessageService

    MessageService.create_user_message_with_uploaded_files(
        session=db, session_id=uuid.UUID(session_id), message_content="with files",
        file_ids=[], agent_file_paths={}, acting_user_id=uuid.UUID(acting_user_id),
    )


@contextmanager
def no_mark_can_be_written() -> Iterator[None]:
    """``agent.outsider_ran_at`` cannot be committed (lock timeout, database down)."""

    def refuse() -> None:
        raise RuntimeError("the mark cannot be written")

    with patch.object(core_db, "create_session", refuse):
        yield


@contextmanager
def recorded_commits(db: Session, log: list[str]) -> Iterator[None]:
    """Note ``mark committed`` in ``log`` when the mark's own session commits."""

    class Recording(NonClosingSessionProxy):
        def __enter__(self):
            return self

        marked = False

        def execute(self, statement, *args):
            self.marked |= bool(getattr(statement, "is_update", False))
            return self._session.execute(statement, *args)

        def commit(self) -> None:
            self._session.commit()
            if self.marked:
                log.append("mark committed")

    with patch.object(core_db, "create_session", lambda: Recording(db)):
        yield
