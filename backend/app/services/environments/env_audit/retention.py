"""Env audit log retention and user-deletion anonymisation (plan §7).

- ``purge``: deletes rows older than ``ENV_AUDIT_LOG_RETENTION_DAYS`` (their
  ``agent_env_action_output`` rows go by FK CASCADE), keeping the newest
  critical-cause ``error`` step/event of every env currently in critical
  state, and marks
  ``in_progress`` roots/reads older than ``STALE_IN_PROGRESS_AFTER`` as
  ``interrupted``. Run hourly by ``retention_scheduler``; tests call it directly.
- ``anonymise_user``: replaces a deleted user's identity on audit rows in
  place. Runs on the caller's session with no commit, so it commits atomically
  with the user delete.
"""

import logging
import uuid
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy import delete, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Session, col, select

from app.core.config import settings
from app.models import AgentEnvActionLog, AgentEnvironment
from app.services.environments.env_audit.catalog import (
    KIND_EVENT,
    KIND_OPERATION,
    KIND_READ,
    KIND_STEP,
    STATUS_ERROR,
    STATUS_IN_PROGRESS,
    STATUS_INTERRUPTED,
)

logger = logging.getLogger(__name__)

PURGE_CHUNK_SIZE = 5000
STALE_IN_PROGRESS_AFTER = timedelta(hours=6)
DELETED_USER_LABEL = "Deleted user"


class EnvAuditRetentionService:
    """Retention and anonymisation for ``agent_env_action_log``."""

    @staticmethod
    def _protected_error_ids(session: Session) -> list[uuid.UUID]:
        """The critical-cause row of each env whose ``critical_state`` is set.

        The newest ``error`` step/event whose ``cause`` is the env's current
        ``critical_cause`` (the row ``mark_critical`` records). Erroring reads
        (terminal / CLI exec on a broken env) and roots never displace it.
        """
        statement = (
            select(AgentEnvActionLog.id)
            .join(
                AgentEnvironment,
                AgentEnvironment.id == AgentEnvActionLog.environment_id,
            )
            .where(
                AgentEnvironment.critical_state == True,  # noqa: E712
                AgentEnvActionLog.status == STATUS_ERROR,
                col(AgentEnvActionLog.kind).in_([KIND_STEP, KIND_EVENT]),
                col(AgentEnvActionLog.cause).is_not(None),
                AgentEnvActionLog.cause == AgentEnvironment.critical_cause,
            )
            .distinct(AgentEnvActionLog.environment_id)
            .order_by(
                AgentEnvActionLog.environment_id,
                sa.desc(AgentEnvActionLog.executed_at),
            )
        )
        error_ids = list(session.exec(statement).all())
        if not error_ids:
            return error_ids
        # Also keep the operation each protected step belongs to, so history
        # views still show the row that explains the critical state.
        operation_ids = session.exec(
            select(AgentEnvActionLog.operation_id).where(
                col(AgentEnvActionLog.id).in_(error_ids),
                col(AgentEnvActionLog.operation_id).is_not(None),
            )
        ).all()
        return list({*error_ids, *operation_ids})

    @staticmethod
    def _mark_stale_in_progress(session: Session, now: datetime) -> int:
        """Close roots/reads left ``in_progress`` (process died mid-op)."""
        cutoff = now - STALE_IN_PROGRESS_AFTER
        started = sa.func.coalesce(
            AgentEnvActionLog.started_at, AgentEnvActionLog.executed_at
        )
        result = session.execute(
            update(AgentEnvActionLog)
            .where(
                AgentEnvActionLog.status == STATUS_IN_PROGRESS,
                col(AgentEnvActionLog.kind).in_([KIND_OPERATION, KIND_READ]),
                started < cutoff,
            )
            # Interruptions are never noise (catalog.is_noise).
            .values(status=STATUS_INTERRUPTED, is_noise=False)
            .execution_options(synchronize_session=False)
        )
        return int(result.rowcount or 0)

    @staticmethod
    def purge(session: Session, now: datetime | None = None) -> int:
        """Apply retention; returns the number of log rows deleted.

        Commits after each chunk. A concurrent second run deletes nothing.
        """
        now = now or datetime.now(UTC)
        cutoff = now - timedelta(days=settings.ENV_AUDIT_LOG_RETENTION_DAYS)
        protected = EnvAuditRetentionService._protected_error_ids(session)

        deleted = 0
        while True:
            chunk_query = (
                select(AgentEnvActionLog.id)
                .where(AgentEnvActionLog.executed_at < cutoff)
                .limit(PURGE_CHUNK_SIZE)
            )
            if protected:
                chunk_query = chunk_query.where(
                    col(AgentEnvActionLog.id).not_in(protected)
                )
            ids = list(session.exec(chunk_query).all())
            if not ids:
                break
            session.execute(
                delete(AgentEnvActionLog)
                .where(col(AgentEnvActionLog.id).in_(ids))
                .execution_options(synchronize_session=False)
            )
            session.commit()
            deleted += len(ids)
            if len(ids) < PURGE_CHUNK_SIZE:
                break

        interrupted = EnvAuditRetentionService._mark_stale_in_progress(session, now)
        session.commit()
        if interrupted:
            logger.info(
                "Env audit retention: %d stale in-progress row(s) marked interrupted",
                interrupted,
            )
        return deleted

    @staticmethod
    def anonymise_user(session: Session, user_id: uuid.UUID) -> int:
        """Strip ``user_id``'s identity from audit rows (plan D15). No commit.

        Owner columns become NULL / "Deleted user"; actor columns likewise, and
        ``meta.source_ip`` is dropped from the user's own rows. Free text
        (summary, detail, output) is left to retention (D18). Returns the
        number of rows updated.
        """
        owner_result = session.execute(
            update(AgentEnvActionLog)
            .where(AgentEnvActionLog.owner_id == user_id)
            .values(owner_id=None, owner_email=DELETED_USER_LABEL)
            .execution_options(synchronize_session=False)
        )
        # ``meta`` may hold a JSON ``null`` scalar (not SQL NULL); ``-`` only
        # applies to objects.
        meta_column = AgentEnvActionLog.meta
        meta_without_ip = sa.case(
            (
                sa.func.jsonb_typeof(meta_column) == "object",
                meta_column.op("-", return_type=JSONB)(sa.cast("source_ip", sa.Text)),
            ),
            else_=meta_column,
        )
        actor_result = session.execute(
            update(AgentEnvActionLog)
            .where(AgentEnvActionLog.actor_user_id == user_id)
            .values(
                actor_user_id=None,
                actor_label=DELETED_USER_LABEL,
                meta=meta_without_ip,
            )
            .execution_options(synchronize_session=False)
        )
        return int(owner_result.rowcount or 0) + int(actor_result.rowcount or 0)
