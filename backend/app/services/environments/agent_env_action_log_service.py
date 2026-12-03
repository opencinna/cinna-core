"""Agent-environment action-log (audit log) service — the query side.

Writes go through ``env_audit.writer.EnvAuditWriter`` (own session,
best-effort). ``record`` stays as a thin back-compat shim over
``EnvAuditWriter.record_step`` for the pre-audit call sites.
"""

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlmodel import Session, asc, col, desc, func, or_, select

from app.models import (
    AgentEnvActionLog,
    AgentEnvActionLogDetailPublic,
    AgentEnvActionLogPublic,
    AgentEnvActionOutput,
    AgentEnvActionOutputPublic,
    AgentEnvAuditCatalogPublic,
)
from app.services.environments.env_audit import catalog as audit_catalog
from app.services.environments.env_audit.catalog import (
    KIND_EVENT,
    KIND_OPERATION,
    KIND_STEP,
)
from app.services.environments.env_audit.writer import EnvAuditWriter

logger = logging.getLogger(__name__)


@dataclass
class EnvAuditFilters:
    """Admin list filters. List fields match any of their values."""

    action: Sequence[str] | None = None
    status: Sequence[str] | None = None
    actor_type: Sequence[str] | None = None
    trigger: Sequence[str] | None = None
    kind: Sequence[str] | None = None
    environment_id: uuid.UUID | None = None
    agent_id: uuid.UUID | None = None
    owner_id: uuid.UUID | None = None
    batch_id: uuid.UUID | None = None
    actor_user_id: uuid.UUID | None = None
    date_from: datetime | None = None
    date_to: datetime | None = None
    include_noise: bool = False
    include_steps: bool = False
    # ILIKE on agent_name / instance_name / owner_email / actor_label.
    search: str | None = None


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _admin_predicates(filters: EnvAuditFilters) -> list[Any]:
    log = AgentEnvActionLog
    preds: list[Any] = []
    for column, values in (
        (log.action, filters.action),
        (log.status, filters.status),
        (log.actor_type, filters.actor_type),
        (log.trigger, filters.trigger),
        (log.kind, filters.kind),
    ):
        if values:
            preds.append(col(column).in_(list(values)))
    for column, value in (
        (log.environment_id, filters.environment_id),
        (log.agent_id, filters.agent_id),
        (log.owner_id, filters.owner_id),
        (log.batch_id, filters.batch_id),
        (log.actor_user_id, filters.actor_user_id),
    ):
        if value is not None:
            preds.append(column == value)
    if filters.date_from is not None:
        preds.append(log.executed_at >= filters.date_from)
    if filters.date_to is not None:
        preds.append(log.executed_at <= filters.date_to)
    if not filters.include_steps:
        preds.append(log.kind != KIND_STEP)
    if not filters.include_noise:
        preds.append(log.is_noise == False)  # noqa: E712
    if filters.search:
        pattern = f"%{_escape_like(filters.search.strip())}%"
        preds.append(
            or_(
                col(log.agent_name).ilike(pattern, escape="\\"),
                col(log.instance_name).ilike(pattern, escape="\\"),
                col(log.owner_email).ilike(pattern, escape="\\"),
                col(log.actor_label).ilike(pattern, escape="\\"),
            )
        )
    return preds


def _environment_predicates(
    environment_id: uuid.UUID, roots_only: bool, include_noise: bool
) -> list[Any]:
    preds: list[Any] = [AgentEnvActionLog.environment_id == environment_id]
    if roots_only:
        preds.append(AgentEnvActionLog.kind != KIND_STEP)
    if not include_noise:
        preds.append(AgentEnvActionLog.is_noise == False)  # noqa: E712
    return preds


class AgentEnvActionLogService:
    """Query agent-environment audit-log rows (writes: ``EnvAuditWriter``)."""

    @staticmethod
    def record(
        db_session: Session,  # noqa: ARG004 - kept for call-site compatibility
        *,
        environment_id: uuid.UUID,
        agent_id: uuid.UUID,
        action: str,
        status: str,
        cause: str | None = None,
        summary: str | None = None,
        detail: str | None = None,
    ) -> uuid.UUID | None:
        """Back-compat shim over ``EnvAuditWriter.record_step``.

        ``db_session`` is ignored: the writer uses its own session (plan D6),
        so the caller's pending state is no longer committed here. Never
        raises; returns the new row id or ``None`` on failure.
        """
        return EnvAuditWriter.record_step(
            environment_id,
            agent_id,
            action,
            status,
            cause=cause,
            summary=summary,
            detail=detail,
        )

    @staticmethod
    def list_for_environment(
        db_session: Session,
        environment_id: uuid.UUID,
        limit: int = 50,
        *,
        skip: int = 0,
        roots_only: bool = False,
        include_noise: bool = True,
    ) -> list[AgentEnvActionLog]:
        """Action-log rows for an environment, newest first.

        All kinds by default (plan D12); ``roots_only`` hides steps.
        """
        statement = (
            select(AgentEnvActionLog)
            .where(*_environment_predicates(environment_id, roots_only, include_noise))
            .order_by(desc(AgentEnvActionLog.executed_at))
            .offset(skip)
            .limit(limit)
        )
        return list(db_session.exec(statement).all())

    @staticmethod
    def count_for_environment(
        db_session: Session,
        environment_id: uuid.UUID,
        *,
        roots_only: bool = False,
        include_noise: bool = True,
    ) -> int:
        """Row count matching ``list_for_environment``'s predicate."""
        statement = (
            select(func.count())
            .select_from(AgentEnvActionLog)
            .where(*_environment_predicates(environment_id, roots_only, include_noise))
        )
        return db_session.exec(statement).one()

    @staticmethod
    def latest_critical(
        db_session: Session,
        environment_id: uuid.UUID,
    ) -> AgentEnvActionLog | None:
        """Most recent ``status="error"`` step/event carrying a ``cause`` —
        the card's primary cause line (erroring reads and roots excluded)."""
        statement = (
            select(AgentEnvActionLog)
            .where(
                AgentEnvActionLog.environment_id == environment_id,
                AgentEnvActionLog.status == "error",
                col(AgentEnvActionLog.kind).in_([KIND_STEP, KIND_EVENT]),
                col(AgentEnvActionLog.cause).is_not(None),
            )
            .order_by(desc(AgentEnvActionLog.executed_at))
            .limit(1)
        )
        return db_session.exec(statement).first()

    @staticmethod
    def get(db_session: Session, log_id: uuid.UUID) -> AgentEnvActionLog | None:
        """One row by id."""
        return db_session.get(AgentEnvActionLog, log_id)

    @staticmethod
    def get_detail(
        db_session: Session, log_id: uuid.UUID
    ) -> AgentEnvActionLogDetailPublic | None:
        """A row with its operation's steps (ascending) and captured outputs."""
        log = db_session.get(AgentEnvActionLog, log_id)
        if log is None:
            return None

        steps: list[AgentEnvActionLog] = []
        if log.kind == KIND_OPERATION:
            steps = list(
                db_session.exec(
                    select(AgentEnvActionLog)
                    .where(
                        AgentEnvActionLog.operation_id == log.operation_id,
                        AgentEnvActionLog.kind == KIND_STEP,
                    )
                    .order_by(asc(AgentEnvActionLog.executed_at))
                ).all()
            )
        outputs = db_session.exec(
            select(AgentEnvActionOutput)
            .where(AgentEnvActionOutput.action_log_id == log.id)
            .order_by(asc(AgentEnvActionOutput.captured_at))
        ).all()

        return AgentEnvActionLogDetailPublic(
            log=AgentEnvActionLogPublic.model_validate(log, from_attributes=True),
            steps=[
                AgentEnvActionLogPublic.model_validate(s, from_attributes=True)
                for s in steps
            ],
            outputs=[
                AgentEnvActionOutputPublic.model_validate(o, from_attributes=True)
                for o in outputs
            ],
        )

    @staticmethod
    def admin_list(
        db_session: Session,
        filters: EnvAuditFilters,
        skip: int = 0,
        limit: int = 50,
    ) -> list[AgentEnvActionLog]:
        """Fleet-wide audit rows matching ``filters``, newest first."""
        statement = (
            select(AgentEnvActionLog)
            .where(*_admin_predicates(filters))
            .order_by(desc(AgentEnvActionLog.executed_at))
            .offset(skip)
            .limit(limit)
        )
        return list(db_session.exec(statement).all())

    @staticmethod
    def admin_count(db_session: Session, filters: EnvAuditFilters) -> int:
        """Row count matching ``admin_list``'s predicate."""
        statement = select(func.count()).select_from(AgentEnvActionLog).where(
            *_admin_predicates(filters)
        )
        return db_session.exec(statement).one()

    @staticmethod
    def catalog() -> AgentEnvAuditCatalogPublic:
        """The filter vocabulary (codes only; the UI owns the labels)."""
        return AgentEnvAuditCatalogPublic(
            actions=list(audit_catalog.ACTIONS),
            triggers=list(audit_catalog.TRIGGERS),
            actor_types=list(audit_catalog.ACTOR_TYPES),
            kinds=list(audit_catalog.KINDS),
            statuses=list(audit_catalog.STATUSES),
        )
