"""Which environment holds an agent's current workspace, and how that moves.

``AgentEnvironment.is_active`` means "this workspace may exist nowhere else":

- A switch never copies over a flagged environment; it copies from one.
- The flag leaves an environment only after a complete copy of its workspace, in
  the commit that flags the target. An interrupted or failed switch therefore
  leaves the old environment current.
- ``Agent.active_environment_id`` says where messages go. It moves at the click,
  and back if the copy is not made.

Between the click and the copy the target must not be used: ``bring_up_lock`` lets
only the switch itself bring it up (``awaits_copy``).

A killed process leaves the pointer on a target that never got its copy. The click
therefore also writes ``PENDING_KEY`` to the target's ``config``, and the next
start of the backend points the agent back (``recover_interrupted_switches``). The
key means something only while messages go to its environment, that one is not
flagged and another one is. A click always rewrites it, so leftovers are harmless.

In rows written before these rules the two markers can disagree. Then both
environments may hold work of their own, so the one messages go to is flagged as
well (``claim_current``). From then on neither is overwritten by the other; a third
environment can still take over either one. If messages go nowhere and nothing is
flagged, the environment used last is flagged at the next click.

Switches run on the main event loop, in the one backend worker. The functions here
do not await, so a click cannot come between a check and its commit.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import ColumnElement
from sqlmodel import Session, col, desc, select

from app.core.db import create_session
from app.models import Agent, AgentEnvironment, Session as ChatSession

logger = logging.getLogger(__name__)

#: In the ``config`` of a switch's target until the workspace is copied.
PENDING_KEY = "workspace_switch_pending"

#: The latest unfinished switch per agent.
_latest: dict[UUID, "WorkspaceSwitch"] = {}


class WorkspaceCopyError(RuntimeError):
    """The workspace was not copied completely; the source is still current."""


@dataclass(eq=False)
class WorkspaceSwitch:
    """One click on Activate. Compared by identity."""

    agent_id: UUID
    target_id: UUID
    #: The target does not hold the current workspace yet.
    needs_copy: bool = True

    def end(self) -> None:
        if self.is_latest():
            del _latest[self.agent_id]

    def is_latest(self) -> bool:
        """False once the user has activated something again."""
        return _latest.get(self.agent_id) is self

    def is_repeated(self) -> bool:
        """Whether a later click chose the same environment."""
        latest = _latest.get(self.agent_id)
        return (
            latest is not None
            and latest is not self
            and latest.target_id == self.target_id
        )


def awaits_copy(env_id: UUID) -> bool:
    """Whether the latest switch of an agent goes here and has not copied yet.

    Called from any thread.
    """
    return any(
        switch.target_id == env_id and switch.needs_copy
        for switch in list(_latest.values())
    )


def set_pending(environment: AgentEnvironment, pending: bool) -> None:
    """Write or remove ``PENDING_KEY``. ``config`` must be fresh. Does not commit."""
    config = dict(environment.config or {})
    if config.pop(PENDING_KEY, False) != pending:
        if pending:
            config[PENDING_KEY] = True
        environment.config = config


def begin(session: Session, agent: Agent, target: AgentEnvironment) -> WorkspaceSwitch:
    """Commit the click: messages go to the target now and wait for the copy.

    The caller has set the target's status, and starts the task that ends the switch.
    """
    # Writing the status locks the row: a start in another thread may be writing its
    # token to ``config``.
    session.flush()
    session.refresh(target)
    switch = WorkspaceSwitch(agent.id, target.id, needs_copy=not target.is_active)
    set_pending(target, switch.needs_copy)
    agent.active_environment_id = target.id
    session.add(target)
    session.add(agent)
    # Before the commit: nobody may see the new pointer and find the target free.
    replaced = _latest.get(switch.agent_id)
    _latest[switch.agent_id] = switch
    try:
        session.commit()
    except BaseException:
        if replaced is None:
            del _latest[switch.agent_id]
        else:
            _latest[switch.agent_id] = replaced
        raise
    return switch


def is_switching(agent_id: UUID) -> bool:
    return agent_id in _latest


def _environments(session: Session, agent_id: UUID) -> list[AgentEnvironment]:
    return list(
        session.exec(
            select(AgentEnvironment)
            .where(AgentEnvironment.agent_id == agent_id)
            .execution_options(populate_existing=True)
        ).all()
    )


def prefer_in_use(agent: Agent) -> ColumnElement[bool]:
    """Sort key for a lookup by ``is_active``: several environments can have it."""
    return desc(AgentEnvironment.id == agent.active_environment_id)


def find_source(
    session: Session, agent_id: UUID, target_id: UUID
) -> AgentEnvironment | None:
    """The environment whose workspace the target takes over, if there is one.

    Of several flagged ones, the one used last.
    """
    holders = [
        env
        for env in _environments(session, agent_id)
        if env.is_active and env.id != target_id
    ]
    return max(
        holders,
        key=lambda env: (env.last_activity_at or env.created_at).replace(tzinfo=None),
        default=None,
    )


def set_holder(environment: AgentEnvironment, holds: bool) -> None:
    environment.is_active = holds
    environment.updated_at = datetime.now(UTC)


def _find_last_used(
    session: Session, agent_id: UUID, target_id: UUID
) -> AgentEnvironment | None:
    """The environment that most likely holds the work when no marker says so.

    It can be the target: then nothing is copied over it. If none was ever used, it
    is another one that has a workspace, or else the one of the latest session.
    """
    envs = [
        env
        for env in _environments(session, agent_id)
        if env.status not in ("creating", "building", "deprecated")
    ]
    used = [env for env in envs if env.last_activity_at]
    if used:
        return max(used, key=lambda env: env.last_activity_at)
    others = {env.id: env for env in envs if env.id != target_id}
    usable = [
        env
        for env in others.values()
        if env.status in ("running", "suspended", "stopped")
    ]
    if usable:
        return max(usable, key=lambda env: env.updated_at)
    latest_session_env_id = session.exec(
        select(ChatSession.environment_id)
        .where(col(ChatSession.environment_id).in_(others))
        .order_by(desc(ChatSession.updated_at))
        .limit(1)
    ).first()
    return others.get(latest_session_env_id)


def claim_current(session: Session, agent: Agent, target_id: UUID) -> None:
    """Flag the environment messages go to, unless a switch to it is in progress.

    It may have been used without ever being flagged. If messages go nowhere and
    nothing is flagged, the one used last is flagged. ``target_id`` is about to be
    activated. ``agent`` must be fresh: an environment that was switched away from
    would get its flag back. Does not commit.
    """
    if agent.active_environment_id is None:
        if not any(env.is_active for env in _environments(session, agent.id)):
            last_used = _find_last_used(session, agent.id, target_id)
            if last_used is not None:
                set_holder(last_used, True)
                session.add(last_used)
        return
    switch = _latest.get(agent.id)
    if switch is not None and switch.target_id == agent.active_environment_id:
        return
    current = session.get(
        AgentEnvironment, agent.active_environment_id, populate_existing=True
    )
    if current is None or current.is_active:
        return
    other = find_source(session, agent.id, current.id)
    if other is not None:
        logger.warning(
            f"Agent {agent.id}: environments {current.id} and {other.id} may both "
            "hold newer work; neither will be copied over the other"
        )
    set_holder(current, True)
    session.add(current)


def holds_uncopied_work(session: Session, environment: AgentEnvironment) -> bool:
    """Whether messages already go to an environment that lacks this one's work."""
    if not environment.is_active:
        return False
    agent = session.get(Agent, environment.agent_id, populate_existing=True)
    if agent is None or agent.active_environment_id in (None, environment.id):
        return False
    current = session.get(
        AgentEnvironment, agent.active_environment_id, populate_existing=True
    )
    return current is not None and not current.is_active


def hand_over(
    session: Session, source: AgentEnvironment | None, target: AgentEnvironment
) -> None:
    """Make the target current, after a complete copy of the source."""
    session.refresh(target)
    set_pending(target, False)
    for env, holds in ((source, False), (target, True)):
        if env is not None:
            set_holder(env, holds)
            session.add(env)
    session.commit()
    switch = _latest.get(target.agent_id)
    if switch is not None and switch.target_id == target.id:
        switch.needs_copy = False


def give_back(session: Session, switch: WorkspaceSwitch) -> None:
    """Send messages to the old environment again if the copy was not made."""
    if not switch.is_latest():
        return
    agent = session.get(Agent, switch.agent_id, populate_existing=True)
    # None: the target was deleted
    if agent is None or agent.active_environment_id not in (switch.target_id, None):
        return
    target = session.get(AgentEnvironment, switch.target_id, populate_existing=True)
    if target is not None and target.is_active:
        return
    source = find_source(session, switch.agent_id, switch.target_id)
    if source is not None:
        agent.active_environment_id = source.id
        session.add(agent)
        session.commit()


def recover_interrupted_switches() -> None:
    """Undo the switches that a killed backend left without their copy.

    Called once at startup, before anything can use the environments. Never raises.
    The target's status is left to the status repair.
    """
    try:
        with create_session() as session:
            agents = session.exec(
                select(Agent)
                .join(
                    AgentEnvironment,
                    col(AgentEnvironment.id) == col(Agent.active_environment_id),
                )
                .where(
                    col(AgentEnvironment.is_active).is_(False),
                    col(AgentEnvironment.config)[PENDING_KEY].as_string() == "true",
                )
            ).all()
            for agent in agents:
                target_id = agent.active_environment_id
                source = find_source(session, agent.id, target_id)
                if source is None:
                    continue
                agent.active_environment_id = source.id
                session.add(agent)
                logger.warning(
                    f"Agent {agent.id}: the switch to environment {target_id} was "
                    f"interrupted before the copy; {source.id} is in use again"
                )
            session.commit()
    except Exception:
        logger.exception("Could not recover interrupted environment switches")
