"""Signing in: GitHub's device flow, polled inside the status request.

There is no poller of our own. A poll is claimed in the database by pushing
``next_poll_at`` past the longest time the call may take, so one browser tab or
worker at a time asks GitHub, and every write after the call is fenced by
``id AND state = 'pending'``: a cancelled or replaced flow drops the tokens.
"""
import asyncio
import logging
import uuid
from datetime import datetime, timedelta
from typing import Any, cast

from sqlalchemy import Row, and_, delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from app.core import db as core_db
from app.core.security import encrypt_field
from app.models import GitHubAccount, GitHubDeviceFlow, GitHubDeviceFlowPublic
from app.models.github.github_account import GitHubDeviceState
from app.services.common.rate_limiter import RateLimiter
from app.services.github import github_api
from app.services.github.errors import (
    GitHubFlowNotFound,
    GitHubTokenRefused,
    GitHubTooManyTries,
    GitHubUnreachable,
)
from app.services.github.token_service import decrypt, require_enabled, utcnow

logger = logging.getLogger(__name__)

_account = GitHubAccount.__table__  # type: ignore[attr-defined]
_flow = GitHubDeviceFlow.__table__  # type: ignore[attr-defined]

MAX_STARTS = 5
START_WINDOW_SECONDS = 600.0
# A poll makes at most three calls (the token, then the account twice), with room.
POLL_LEASE = timedelta(seconds=3 * github_api.CALL_TIMEOUT_SECONDS + 10)
_USER_READ_TRIES = 2
_USER_READ_PAUSE_SECONDS = 1

_ENDED: dict[str, GitHubDeviceState] = {
    "access_denied": "denied",
    "expired_token": "expired",
}

_starts = RateLimiter(window_seconds=START_WINDOW_SECONDS)


class GitHubDeviceFlowService:
    @classmethod
    async def start(cls, user_id: uuid.UUID) -> GitHubDeviceFlowPublic:
        """The user's sign-in in progress, or a new one.

        Calls GitHub: the caller holds no database connection.
        """
        require_enabled()
        with core_db.create_session() as session:
            flow = cls.live_flow(session, user_id)
        if flow is not None:
            return flow
        retry_after = _starts.check(str(user_id), MAX_STARTS)
        if retry_after is not None:
            raise GitHubTooManyTries(retry_after=int(retry_after) + 1)

        code = await github_api.request_device_code()
        now = utcnow()
        values = {
            "id": uuid.uuid4(),
            "device_code": encrypt_field(code.device_code.get_secret_value()),
            "user_code": code.user_code,
            "verification_uri": code.verification_uri,
            "interval_s": code.interval,
            "next_poll_at": now + timedelta(seconds=code.interval),
            "expires_at": now + timedelta(seconds=code.expires_in),
            "state": "pending",
            "created_at": now,
        }
        with core_db.create_session() as session:
            try:
                # A flow another tab started meanwhile stays; this code is dropped.
                session.execute(
                    insert(_flow)
                    .values(user_id=user_id, **values)
                    .on_conflict_do_update(
                        index_elements=[_flow.c.user_id],
                        set_=values,
                        where=or_(_flow.c.state != "pending", _flow.c.expires_at <= now),
                    )
                )
                session.commit()
            except IntegrityError:  # The user was deleted meanwhile.
                session.rollback()
                raise GitHubFlowNotFound() from None
            flow = cls.live_flow(session, user_id)
        if flow is None:
            raise GitHubFlowNotFound()
        return flow

    @staticmethod
    def live_flow(session: Session, user_id: uuid.UUID) -> GitHubDeviceFlowPublic | None:
        """The user's pending, unexpired flow. Database only."""
        row = session.execute(
            select(_flow).where(
                _flow.c.user_id == user_id,
                _flow.c.state == "pending",
                _flow.c.expires_at > utcnow(),
            )
        ).one_or_none()
        if row is None:
            return None
        return GitHubDeviceFlowPublic(
            flow_id=row.id,
            user_code=row.user_code,
            verification_uri=row.verification_uri,
            expires_at=row.expires_at,
            interval=row.interval_s,
        )

    @classmethod
    async def poll(cls, user_id: uuid.UUID, flow_id: uuid.UUID) -> GitHubDeviceState:
        """Where the sign-in stands, asking GitHub when it is time to.

        Calls GitHub: the caller holds no database connection.
        """
        require_enabled()
        claimed = cls._claim_poll(user_id, flow_id)
        if not isinstance(claimed, Row):
            return claimed
        device_code = decrypt(claimed.device_code)
        if device_code is None:
            return cls._end(flow_id, "failed")
        try:
            answer = await github_api.poll_device_token(device_code, utcnow())
        except GitHubUnreachable:
            return cls._keep_pending(flow_id, claimed.interval_s)
        if answer.pair is not None:
            return await cls._connect(user_id, flow_id, answer.pair)
        if answer.error in ("", "authorization_pending"):
            return cls._keep_pending(flow_id, claimed.interval_s)
        if answer.error == "slow_down":
            slower = max(claimed.interval_s + 5, answer.interval or 0)
            return cls._keep_pending(flow_id, slower)
        logger.info("GitHub sign-in of user %s ended: %s", user_id, answer.error)
        return cls._end(flow_id, _ENDED.get(answer.error, "failed"))

    @staticmethod
    def cancel(user_id: uuid.UUID, flow_id: uuid.UUID) -> None:
        """Drop a sign-in that is not done. Database only.

        A ``connected`` one stays (its account is signed out through the account);
        asking is still answered as done.
        """
        mine = (_flow.c.id == flow_id, _flow.c.user_id == user_id)
        with core_db.create_session() as session:
            result = session.execute(delete(_flow).where(*mine, _flow.c.state != "connected"))
            kept = bool(
                not result.rowcount
                and session.execute(select(_flow.c.id).where(*mine)).first()
            )
            session.commit()
        if not result.rowcount and not kept:
            raise GitHubFlowNotFound()

    # ── Steps of a poll ─────────────────────────────────────────────────────

    @classmethod
    def _claim_poll(
        cls, user_id: uuid.UUID, flow_id: uuid.UUID
    ) -> Row[Any] | GitHubDeviceState:
        """The flow row when this caller is to ask GitHub, else the answer."""
        now = utcnow()
        with core_db.create_session() as session:
            row = session.execute(
                select(_flow)
                .where(_flow.c.id == flow_id, _flow.c.user_id == user_id)
                .with_for_update()
            ).one_or_none()
            if row is None:
                session.rollback()
                raise GitHubFlowNotFound()
            if row.state == "pending" and row.expires_at > now and row.next_poll_at <= now:
                session.execute(
                    update(_flow)
                    .where(_flow.c.id == flow_id)
                    .values(next_poll_at=now + POLL_LEASE)
                )
                session.commit()
                return row
            session.commit()
        if row.state == "pending" and row.expires_at <= now and row.next_poll_at <= now:
            return cls._end(flow_id, "expired")
        return cast(GitHubDeviceState, row.state)

    @classmethod
    def _keep_pending(cls, flow_id: uuid.UUID, interval_s: int) -> GitHubDeviceState:
        return cls._fenced(
            flow_id,
            "pending",
            interval_s=interval_s,
            next_poll_at=utcnow() + timedelta(seconds=interval_s),
        )

    @classmethod
    def _end(cls, flow_id: uuid.UUID, state: GitHubDeviceState) -> GitHubDeviceState:
        return cls._fenced(flow_id, state, device_code=None)

    @classmethod
    def _fenced(
        cls, flow_id: uuid.UUID, state: GitHubDeviceState, **values: Any
    ) -> GitHubDeviceState:
        with core_db.create_session() as session:
            won = cls._write_fenced(session, flow_id, state=state, **values)
            session.commit()
            return state if won else cls._stored_state(session, flow_id)

    @staticmethod
    def _write_fenced(session: Session, flow_id: uuid.UUID, **values: Any) -> bool:
        result = session.execute(
            update(_flow)
            .where(and_(_flow.c.id == flow_id, _flow.c.state == "pending"))
            .values(**values)
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    @staticmethod
    def _stored_state(session: Session, flow_id: uuid.UUID) -> GitHubDeviceState:
        state = session.execute(
            select(_flow.c.state).where(_flow.c.id == flow_id)
        ).scalar_one_or_none()
        if state is None:
            raise GitHubFlowNotFound()
        return cast(GitHubDeviceState, state)

    @classmethod
    async def _connect(
        cls, user_id: uuid.UUID, flow_id: uuid.UUID, pair: github_api.TokenPair
    ) -> GitHubDeviceState:
        """Store the sign-in. The device code is spent: failing here ends the flow."""
        user = None
        for attempt in range(_USER_READ_TRIES):
            if attempt:
                await asyncio.sleep(_USER_READ_PAUSE_SECONDS)
            try:
                user = await github_api.get_user(pair.access_token)
                break
            except (GitHubUnreachable, GitHubTokenRefused):
                continue
        if user is None:
            return cls._end(flow_id, "failed")

        refresh = pair.refresh_token
        now: datetime = utcnow()
        values = {
            "github_user_id": user.id,
            "login": user.login,
            "name": user.name,
            "state": "connected",
            "access_token": encrypt_field(pair.access_token.get_secret_value()),
            "refresh_token": encrypt_field(refresh.get_secret_value()) if refresh else None,
            "access_expires_at": pair.access_expires_at,
            "refresh_expires_at": pair.refresh_expires_at,
            "refresh_claim": None,
            "refresh_claimed_until": None,
            "coverage": None,
            "coverage_checked_at": None,
            "updated_at": now,
        }
        with core_db.create_session() as session:
            if not cls._write_fenced(session, flow_id, state="connected", device_code=None):
                session.rollback()
                return cls._stored_state(session, flow_id)
            session.execute(
                insert(_account)
                .values(
                    id=uuid.uuid4(), user_id=user_id, generation=1, created_at=now, **values
                )
                .on_conflict_do_update(
                    index_elements=[_account.c.user_id],
                    set_={**values, "generation": _account.c.generation + 1},
                )
            )
            session.commit()
        logger.info("User %s signed in to GitHub", user_id)
        return "connected"
