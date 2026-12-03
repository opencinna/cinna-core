"""Write side of the agent-environment audit log.

Every method:
- opens its **own** DB session via ``core_db.create_session()`` (resolved at
  call time, so the test ``app.core.db.create_session`` patch applies) and
  never touches the caller's session — no commit of the caller's pending
  state, and the row survives a caller rollback (plan D6);
- reads actor/trigger/batch/open-operation from ``current_env_action()``;
- swallows and logs every exception: auditing must never break the operation
  it records. Methods that return an id return ``None`` on failure.

Root (``kind="operation"``) rows are inserted ``in_progress`` by
``open_operation`` and updated once by ``finish_operation`` (plan D3). Step,
read and event rows are immutable after insert (``finish_read`` closes a read
row once, the same way a root is finished).
"""

import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from sqlmodel import Session, desc, select

from app.core import db as core_db
from app.models import Agent, AgentEnvActionLog, AgentEnvironment, User
from app.services.environments.env_audit.catalog import (
    KIND_EVENT,
    KIND_OPERATION,
    KIND_READ,
    KIND_STEP,
    SCOPE_ENVIRONMENT,
    STATUS_ERROR,
    STATUS_IN_PROGRESS,
    STATUS_SUCCESS,
    is_noise,
    snapshot_versions,
)
from app.services.environments.env_audit.context import current_env_action

logger = logging.getLogger(__name__)


@contextmanager
def _own_session() -> Iterator[Session]:
    """The writer's own session; rolled back on error before it propagates."""
    with core_db.create_session() as session:
        try:
            yield session
        except Exception:
            session.rollback()
            raise


def _now() -> datetime:
    return datetime.now(UTC)


def _duration_ms(started_at: datetime | None, finished_at: datetime) -> int | None:
    if started_at is None:
        return None
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=UTC)
    return max(0, int((finished_at - started_at).total_seconds() * 1000))


def _actor_fields() -> dict[str, Any]:
    ctx = current_env_action()
    return {
        "actor_type": ctx.actor_type,
        "actor_user_id": ctx.actor_user_id,
        "actor_label": ctx.actor_label,
        "trigger": ctx.trigger,
        "batch_id": ctx.batch_id,
    }


def _identity_fields(
    session: Session,
    *,
    environment_id: uuid.UUID | None,
    agent_id: uuid.UUID | None,
    env: AgentEnvironment | None = None,
    agent: Agent | None = None,
) -> dict[str, Any]:
    """Denormalized env/agent/owner names for a row.

    Uses the passed objects when given (read their attributes only, never
    attach them to ``session``); otherwise loads by id in the writer's session.
    Missing rows leave the fields ``None``.
    """
    if env is None and environment_id is not None:
        env = session.get(AgentEnvironment, environment_id)
    if agent_id is None and env is not None:
        agent_id = env.agent_id
    if agent is None and agent_id is not None:
        agent = session.get(Agent, agent_id)

    owner_id = agent.owner_id if agent is not None else None
    owner = session.get(User, owner_id) if owner_id is not None else None
    return {
        "environment_id": environment_id,
        "agent_id": agent_id,
        "agent_name": agent.name if agent is not None else None,
        "owner_id": owner_id,
        "owner_email": owner.email if owner is not None else None,
        "instance_name": env.instance_name if env is not None else None,
        "env_template": env.env_name if env is not None else None,
    }


class EnvAuditWriter:
    """Static writer for ``agent_env_action_log`` rows (best-effort)."""

    # ── Operations (roots) ──────────────────────────────────────────────────

    @staticmethod
    def open_operation(
        env: AgentEnvironment,
        agent: Agent | None,
        action: str,
        *,
        meta: dict[str, Any] | None = None,
    ) -> uuid.UUID | None:
        """Insert an ``in_progress`` root row; return its id (= operation_id).

        ``is_noise`` is set provisionally from the in-progress status so a
        routine automatic op stays hidden from the default list for its whole
        life; ``finish_operation`` recomputes it on the final status (an error
        or interruption is never noise).
        """
        try:
            with _own_session() as session:
                started = _now()
                log_id = uuid.uuid4()
                actor = _actor_fields()
                row = AgentEnvActionLog(
                    id=log_id,
                    operation_id=log_id,
                    scope=SCOPE_ENVIRONMENT,
                    kind=KIND_OPERATION,
                    action=action,
                    status=STATUS_IN_PROGRESS,
                    executed_at=started,
                    started_at=started,
                    versions_before=snapshot_versions(env),
                    meta=meta,
                    is_noise=is_noise(
                        KIND_OPERATION, action, actor["trigger"], STATUS_IN_PROGRESS
                    ),
                    **_identity_fields(
                        session,
                        environment_id=env.id,
                        agent_id=agent.id if agent is not None else env.agent_id,
                        env=env,
                        agent=agent,
                    ),
                    **actor,
                )
                session.add(row)
                session.commit()
                return log_id
        except Exception as e:
            logger.warning(
                f"Env audit: failed to open {action} operation for env "
                f"{getattr(env, 'id', None)}: {e}"
            )
            return None

    @staticmethod
    def finish_operation(
        log_id: uuid.UUID | None,
        env: AgentEnvironment | None,
        status: str,
        summary: str | None = None,
        detail: str | None = None,
        cause: str | None = None,
        *,
        meta: dict[str, Any] | None = None,
    ) -> None:
        """Finish a root row: the single update of an operation (plan D3).

        Step-error rollup (D14): when a step of this operation recorded
        ``error`` and the requested status is ``success``, the root is written
        ``error`` with the last failing step's ``cause``/``summary`` and
        ``meta.failed_step_id``. A root's own error keeps its own
        ``cause``/``summary``/``detail``, filling only missing ones from the
        step. ``is_noise`` is computed on the final status.
        """
        if log_id is None:
            return
        try:
            with _own_session() as session:
                row = session.get(AgentEnvActionLog, log_id)
                if row is None:
                    logger.warning(f"Env audit: root {log_id} not found at finish")
                    return

                merged_meta = dict(row.meta or {})
                if meta:
                    merged_meta.update(meta)

                final_status = status
                failed_step = EnvAuditWriter._last_failed_step(session, row.operation_id)
                if failed_step is not None:
                    merged_meta["failed_step_id"] = str(failed_step.id)
                    if final_status == STATUS_SUCCESS:
                        final_status = STATUS_ERROR
                    if final_status == STATUS_ERROR:
                        cause = cause or failed_step.cause
                        summary = summary or failed_step.summary

                finished = _now()
                row.status = final_status
                row.cause = cause
                row.summary = summary
                row.detail = detail
                row.finished_at = finished
                row.duration_ms = _duration_ms(row.started_at, finished)
                if env is not None:
                    try:
                        row.versions_after = snapshot_versions(env)
                    except Exception as e:  # a deleted/expired env row
                        logger.debug(f"Env audit: no versions_after for {log_id}: {e}")
                row.meta = merged_meta or None
                row.is_noise = is_noise(row.kind, row.action, row.trigger, final_status)
                session.add(row)
                session.commit()
        except Exception as e:
            logger.warning(f"Env audit: failed to finish operation {log_id}: {e}")

    @staticmethod
    def annotate_operation(
        log_id: uuid.UUID | None, meta: dict[str, Any]
    ) -> None:
        """Merge ``meta`` into an operation root (no status / noise change).

        Used for flags discovered mid-operation (``core_version_drift``).
        ``finish_operation`` re-reads the row, so the keys survive the finish.
        """
        if log_id is None or not meta:
            return
        try:
            with _own_session() as session:
                row = session.get(AgentEnvActionLog, log_id)
                if row is None:
                    return
                row.meta = {**(row.meta or {}), **meta}
                session.add(row)
                session.commit()
        except Exception as e:
            logger.warning(f"Env audit: failed to annotate operation {log_id}: {e}")

    @staticmethod
    def _last_failed_step(
        session: Session, operation_id: uuid.UUID
    ) -> AgentEnvActionLog | None:
        statement = (
            select(AgentEnvActionLog)
            .where(
                AgentEnvActionLog.operation_id == operation_id,
                AgentEnvActionLog.kind == KIND_STEP,
                AgentEnvActionLog.status == STATUS_ERROR,
            )
            .order_by(desc(AgentEnvActionLog.executed_at))
            .limit(1)
        )
        return session.exec(statement).first()

    # ── Steps / standalone events ───────────────────────────────────────────

    @staticmethod
    def record_step(
        environment_id: uuid.UUID | None,
        agent_id: uuid.UUID | None,
        action: str,
        status: str,
        *,
        cause: str | None = None,
        summary: str | None = None,
        detail: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> uuid.UUID | None:
        """Record an immutable sub-action row.

        ``kind="step"`` under the open operation when the context's
        ``operation_env_id`` is this env; otherwise a standalone
        ``kind="event"`` row (its own ``operation_id``).
        """
        try:
            ctx = current_env_action()
            in_operation = (
                ctx.operation_id is not None
                and environment_id is not None
                and ctx.operation_env_id == environment_id
            )
            kind = KIND_STEP if in_operation else KIND_EVENT
            log_id = uuid.uuid4()
            with _own_session() as session:
                actor = _actor_fields()
                row = AgentEnvActionLog(
                    id=log_id,
                    operation_id=ctx.operation_id if in_operation else log_id,
                    scope=SCOPE_ENVIRONMENT,
                    kind=kind,
                    action=action,
                    status=status,
                    cause=cause,
                    summary=summary,
                    detail=detail,
                    meta=meta,
                    is_noise=is_noise(kind, action, actor["trigger"], status),
                    **_identity_fields(
                        session, environment_id=environment_id, agent_id=agent_id
                    ),
                    **actor,
                )
                session.add(row)
                session.commit()
            return log_id
        except Exception as e:
            logger.warning(
                f"Env audit: failed to record {action} for env {environment_id}: {e}"
            )
            return None

    # ── Audited reads ───────────────────────────────────────────────────────

    @staticmethod
    def record_read(
        environment_id: uuid.UUID | None,
        agent_id: uuid.UUID | None,
        action: str,
        *,
        status: str = STATUS_SUCCESS,
        summary: str | None = None,
        detail: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> uuid.UUID | None:
        """Insert a ``kind="read"`` row (terminal, logs follow, CLI exec...).

        Long-lived reads pass ``status="in_progress"`` and close the row with
        ``finish_read``; one-shot reads record their final status directly.
        """
        try:
            log_id = uuid.uuid4()
            started = _now()
            with _own_session() as session:
                actor = _actor_fields()
                row = AgentEnvActionLog(
                    id=log_id,
                    operation_id=log_id,
                    scope=SCOPE_ENVIRONMENT,
                    kind=KIND_READ,
                    action=action,
                    status=status,
                    summary=summary,
                    detail=detail,
                    meta=meta,
                    executed_at=started,
                    started_at=started,
                    is_noise=is_noise(KIND_READ, action, actor["trigger"], status),
                    **_identity_fields(
                        session, environment_id=environment_id, agent_id=agent_id
                    ),
                    **actor,
                )
                session.add(row)
                session.commit()
            return log_id
        except Exception as e:
            logger.warning(
                f"Env audit: failed to record read {action} for env "
                f"{environment_id}: {e}"
            )
            return None

    @staticmethod
    def finish_read(
        log_id: uuid.UUID | None,
        meta: dict[str, Any] | None = None,
        *,
        status: str = STATUS_SUCCESS,
        summary: str | None = None,
    ) -> None:
        """Close a read row: finished_at, duration_ms, merged ``meta``."""
        if log_id is None:
            return
        try:
            with _own_session() as session:
                row = session.get(AgentEnvActionLog, log_id)
                if row is None:
                    return
                finished = _now()
                row.status = status
                if summary is not None:
                    row.summary = summary
                row.finished_at = finished
                row.duration_ms = _duration_ms(row.started_at, finished)
                if meta:
                    row.meta = {**(row.meta or {}), **meta}
                row.is_noise = is_noise(row.kind, row.action, row.trigger, status)
                session.add(row)
                session.commit()
        except Exception as e:
            logger.warning(f"Env audit: failed to finish read {log_id}: {e}")
