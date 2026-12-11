"""The user's GitHub token: never handed out with under ten minutes left.

GitHub rotates both tokens on a refresh, so two refreshes at once, or a lost
answer, cost the user the sign-in. A refresh is therefore claimed in the
database first (``github_account.refresh_claim``), runs without a connection,
and is stored before anybody gets the new token.
"""
import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from cryptography.fernet import InvalidToken
from pydantic import SecretStr
from sqlalchemy import Row, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session

from app.core import db as core_db
from app.core.config import settings
from app.core.security import decrypt_field, encrypt_field
from app.models import GitHubAccount
from app.services.github import github_api
from app.services.github.errors import (
    GitHubOff,
    GitHubReconnectNeeded,
    GitHubSignInNeeded,
    GitHubUnreachable,
)

logger = logging.getLogger(__name__)

_account = GitHubAccount.__table__  # type: ignore[attr-defined]

MIN_VALIDITY = timedelta(minutes=10)
# A token GitHub refuses is replaced at most this often (an outage must not
# rotate the pair every few seconds).
REPLACE_REFUSED_AFTER = timedelta(seconds=60)
# Longer than one GitHub call may take, so a holder's call never outlives its claim.
CLAIM_SECONDS = 30
LOSER_WAIT_SECONDS = 25.0
LOSER_POLL_SECONDS = 0.25
# GitHub's answers that mean the sign-in is over. Anything else is transient.
_DEAD_SIGN_IN = frozenset({"bad_refresh_token", "incorrect_client_credentials"})

# Refreshes out now: the loop keeps only weak references to its tasks.
_refreshes: set[asyncio.Task[Any]] = set()


@dataclass(frozen=True)
class GitHubAccess:
    """A usable token and whose it is."""

    token: SecretStr
    # None: GitHub named no expiry.
    expires_at: datetime | None
    account_id: uuid.UUID
    generation: int
    github_user_id: int
    login: str
    name: str

    @property
    def noreply_email(self) -> str:
        return noreply_email(self.github_user_id, self.login)


@dataclass(frozen=True)
class _Claim:
    id: uuid.UUID
    account_id: uuid.UUID
    generation: int
    refresh_token: SecretStr
    # The stored ciphertext the token was read from: what the answer is fenced on.
    refresh_cipher: str


def noreply_email(github_user_id: int, login: str) -> str:
    """The address GitHub links a user's commits by, without revealing theirs."""
    return f"{github_user_id}+{login}@users.noreply.github.com"


def utcnow() -> datetime:
    return datetime.now(UTC)


def require_enabled() -> None:
    if not settings.GITHUB_APP_CLIENT_ID:
        raise GitHubOff()


def decrypt(value: str | None) -> SecretStr | None:
    """A stored secret; None when absent or no longer readable (key changed)."""
    if not value:
        return None
    try:
        return SecretStr(decrypt_field(value))
    except (InvalidToken, ValueError):
        return None


def is_signed_out_for_good(row: Row[Any], now: datetime) -> bool:
    """The account needs a new sign-in: GitHub said so, or the pair has run out."""
    if row.state != "connected":
        return True
    if row.access_token and (
        row.access_expires_at is None or row.access_expires_at - now >= MIN_VALIDITY
    ):
        return False
    if not row.refresh_token:
        return True
    return row.refresh_expires_at is not None and row.refresh_expires_at <= now


class GitHubTokenService:
    @classmethod
    async def get_access(cls, user_id: uuid.UUID) -> GitHubAccess:
        """The user's token, refreshed when it is about to expire.

        Calls GitHub: the caller holds no database connection. Cancelling the
        caller does not cancel a refresh under way.

        Raises:
            GitHubOff, GitHubSignInNeeded, GitHubReconnectNeeded,
            GitHubUnreachable (transient; the sign-in is kept).
        """
        require_enabled()
        outcome = cls._fresh_or_claim(user_id)
        if isinstance(outcome, GitHubAccess):
            return outcome
        if outcome is None:
            return await cls._await_other_refresh(user_id)
        task = asyncio.create_task(cls._refresh(user_id, outcome))
        _refreshes.add(task)
        task.add_done_callback(_refresh_done)
        return await asyncio.shield(task)

    # ── Database only ───────────────────────────────────────────────────────

    @classmethod
    def _fresh_or_claim(cls, user_id: uuid.UUID) -> GitHubAccess | _Claim | None:
        """The fresh token, or our claim to refresh it, or None: another holds it."""
        with core_db.create_session() as session:
            access = cls._fresh(cls._read(session, user_id))
            if access is not None:
                return access
            # Read again under the row lock: another refresh may have just ended.
            row = cls._read(session, user_id, lock=True)
            access = cls._fresh(row)
            if access is not None:
                session.commit()
                return access
            now = utcnow()
            if row.refresh_claim is not None and row.refresh_claimed_until > now:
                session.commit()
                return None
            refresh_token = decrypt(row.refresh_token)
            if refresh_token is None and row.refresh_token:
                # Unreadable (the key changed?): keep the rows, do not guess.
                session.commit()
                raise GitHubReconnectNeeded()
            if refresh_token is None or is_signed_out_for_good(row, now):
                cls._mark_reconnect(session, _account.c.id == row.id)
                session.commit()
                raise GitHubReconnectNeeded()
            claim = _Claim(
                uuid.uuid4(), row.id, row.generation, refresh_token, row.refresh_token
            )
            session.execute(
                update(_account)
                .where(_account.c.id == row.id)
                .values(
                    refresh_claim=claim.id,
                    refresh_claimed_until=now + timedelta(seconds=CLAIM_SECONDS),
                )
            )
            session.commit()
            return claim

    @staticmethod
    def _read(session: Session, user_id: uuid.UUID, lock: bool = False) -> Row[Any]:
        """The account row of a live sign-in."""
        query = select(_account).where(_account.c.user_id == user_id)
        if lock:
            query = query.with_for_update()
        row = session.execute(query).one_or_none()
        if row is None:
            raise GitHubSignInNeeded()
        if row.state != "connected":
            raise GitHubReconnectNeeded()
        return row

    @staticmethod
    def _fresh(row: Row[Any]) -> GitHubAccess | None:
        if (
            row.access_expires_at is not None
            and row.access_expires_at - utcnow() < MIN_VALIDITY
        ):
            return None
        token = decrypt(row.access_token)
        return GitHubTokenService._access(row, token) if token else None

    @staticmethod
    def _access(row: Row[Any], token: SecretStr) -> GitHubAccess:
        return GitHubAccess(
            token=token,
            expires_at=row.access_expires_at,
            account_id=row.id,
            generation=row.generation,
            github_user_id=row.github_user_id,
            login=row.login,
            name=row.name,
        )

    @staticmethod
    def _mark_reconnect(session: Session, *where: Any) -> bool:
        result = session.execute(
            update(_account)
            .where(*where)
            .values(
                state="reconnect",
                access_token=None,
                refresh_token=None,
                access_expires_at=None,
                refresh_expires_at=None,
                refresh_claim=None,
                refresh_claimed_until=None,
                updated_at=utcnow(),
            )
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    # ── With GitHub ─────────────────────────────────────────────────────────

    @classmethod
    async def _refresh(cls, user_id: uuid.UUID, claim: _Claim) -> GitHubAccess:
        # Fenced on the pair we spent, not on the claim: a slow pool checkout can
        # outlive the claim, and then a second worker has spent the same token.
        unchanged = (
            _account.c.id == claim.account_id,
            _account.c.generation == claim.generation,
            _account.c.refresh_token == claim.refresh_cipher,
        )
        answer = None
        try:
            answer = await github_api.refresh_tokens(claim.refresh_token, utcnow())
        except GitHubUnreachable:
            pass
        pair = answer.pair if answer else None
        dead = answer is not None and pair is None and answer.error in _DEAD_SIGN_IN

        for attempt in (1, 2):
            try:
                with core_db.create_session() as session:
                    cls._settle(session, claim, unchanged, pair, dead, user_id)
                    session.commit()
                    # Read back, not the pair: a sign-in or a sign-out meanwhile won.
                    row = cls._read(session, user_id)
                break
            except SQLAlchemyError:
                if attempt == 2:
                    logger.error("GitHub tokens of user %s could not be stored", user_id)
                    raise GitHubUnreachable() from None
        access = cls._fresh(row)
        if access is None:
            raise GitHubUnreachable()
        return access

    @classmethod
    def _settle(
        cls,
        session: Session,
        claim: _Claim,
        unchanged: tuple[Any, ...],
        pair: github_api.TokenPair | None,
        dead: bool,
        user_id: uuid.UUID,
    ) -> None:
        if pair is not None:
            refresh = pair.refresh_token
            session.execute(
                update(_account)
                .where(*unchanged)
                .values(
                    access_token=encrypt_field(pair.access_token.get_secret_value()),
                    access_expires_at=pair.access_expires_at,
                    refresh_token=encrypt_field(refresh.get_secret_value())
                    if refresh
                    else None,
                    refresh_expires_at=pair.refresh_expires_at,
                    refresh_claim=None,
                    refresh_claimed_until=None,
                    updated_at=utcnow(),
                )
            )
        elif dead:
            if cls._mark_reconnect(session, *unchanged):
                logger.info("GitHub ended the sign-in of user %s", user_id)
        else:
            session.execute(
                update(_account)
                .where(
                    _account.c.id == claim.account_id,
                    _account.c.refresh_claim == claim.id,
                    _account.c.generation == claim.generation,
                )
                .values(refresh_claim=None, refresh_claimed_until=None)
            )

    @classmethod
    async def replace_refused(
        cls, user_id: uuid.UUID, access: GitHubAccess
    ) -> GitHubAccess:
        """A new token after GitHub refused ``access`` (revoked on github.com).

        Makes the stored token count as expired, so the refresh token is spent
        for a new pair. Calls GitHub: the caller holds no database connection.

        Raises:
            GitHubUnreachable: the pair was stored under a minute ago (an outage
                must not rotate it every few seconds), or as ``get_access``.
            GitHubReconnectNeeded: nothing to refresh with, or as ``get_access``.
        """
        require_enabled()
        with core_db.create_session() as session:
            row = cls._read(session, user_id, lock=True)
            stored = decrypt(row.access_token)
            same = (
                row.generation == access.generation
                and stored is not None
                and stored.get_secret_value() == access.token.get_secret_value()
            )
            if same:
                if utcnow() - row.updated_at < REPLACE_REFUSED_AFTER:
                    session.commit()
                    raise GitHubUnreachable()
                if not row.refresh_token:
                    cls._mark_reconnect(session, _account.c.id == row.id)
                    session.commit()
                    raise GitHubReconnectNeeded()
                session.execute(
                    update(_account)
                    .where(_account.c.id == row.id)
                    .values(access_expires_at=utcnow())
                )
            session.commit()
        return await cls.get_access(user_id)

    @classmethod
    async def _await_other_refresh(cls, user_id: uuid.UUID) -> GitHubAccess:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + LOSER_WAIT_SECONDS
        while loop.time() < deadline:
            await asyncio.sleep(LOSER_POLL_SECONDS)
            with core_db.create_session() as session:
                row = cls._read(session, user_id)
            access = cls._fresh(row)
            if access is not None:
                return access
            if row.refresh_claim is None:
                break  # Its refresh failed for now.
        raise GitHubUnreachable()


def _refresh_done(task: asyncio.Task[Any]) -> None:
    _refreshes.discard(task)
    if not task.cancelled():
        task.exception()  # Retrieved: the caller may have been cancelled.
