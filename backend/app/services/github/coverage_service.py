"""Which repositories the user's installations of the OpenCinna app reach.

``github_account.coverage`` holds::

    {"installations": [{"id": 7, "owner": "acme", "owner_type": "Organization",
                        "selection": "selected", "repositories": ["acme/shop"]}],
     "visibility": {"acme/specs": {"public": true, "checked_at": "<iso>"}}}

(``public`` null: GitHub could not say.)

``repositories`` only for a ``selected`` installation; ``visibility`` (keys
lowercased) only for repositories no installation covers.

Two halves. :func:`load_account` and :func:`repository_state` never call
GitHub, so a turn may use them. :class:`GitHubCoverageService` does.
"""
import asyncio
import logging
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlsplit

from sqlalchemy import select, update
from sqlmodel import Session

from app.core import db as core_db
from app.models import GitHubAccount, GitHubRepositoriesPublic, GitHubRepositoryPublic
from app.services.github import github_api
from app.services.github.errors import (
    GitHubError,
    GitHubInstallationUnavailable,
    GitHubTokenRefused,
    GitHubUnreachable,
)
from app.services.github.github_api import AppInstallation, Repository
from app.services.github.token_service import (
    GitHubAccess,
    GitHubTokenService,
    is_signed_out_for_good,
    utcnow,
)
from app.services.plugins.plugin_needs import normalize_repo_url

logger = logging.getLogger(__name__)

_account = GitHubAccount.__table__  # type: ignore[attr-defined]

RepositoryAccess = Literal["read", "write"]
RepositoryState = Literal[
    "needs_choice",
    "unsupported_host",
    "needs_sign_in",
    "needs_reconnect",
    "needs_access",
    "ready",
    "unknown",
]
CoverageAnswer = Literal["covered", "not_installed", "repo_not_selected", "unknown"]

# A user's installations are read again at most this often; for the sake of one
# uncovered repository (the token endpoint), at most once a minute.
REFRESH_AFTER = timedelta(seconds=10)
UNCOVERED_REFRESH_AFTER = timedelta(seconds=60)
VISIBILITY_AFTER = timedelta(seconds=60)
# A repository's last visibility answer is kept this long when re-reads fail.
VISIBILITY_KEPT_FOR = timedelta(hours=24)
# How long a route waits. The read goes on without it and is stored.
ROUTE_BUDGET_SECONDS = 5.0
_READ_MAX_SECONDS = 60.0
_MAX_VISIBILITY = 500

PAGE_SIZE = 50
MAX_LISTED = 500
_LIST_MAX_SECONDS = 20.0


# ── The cached row (no GitHub call) ─────────────────────────────────────────


@dataclass(frozen=True)
class Installation(AppInstallation):
    # Lowercased full names; empty for ``selection == "all"``.
    repositories: frozenset[str] = frozenset()


@dataclass(frozen=True)
class CachedAccount:
    """A user's sign-in and coverage as stored. Holds no token."""

    state: Literal["connected", "reconnect"]
    login: str
    generation: int
    # None: the installations were never read.
    installations: tuple[Installation, ...] | None
    coverage_checked_at: datetime | None
    # Lowercased full name → (public, or None when GitHub could not say; when read).
    visibility: dict[str, tuple[bool | None, datetime]] = field(default_factory=dict)


@dataclass(frozen=True)
class RepositoryStanding:
    state: RepositoryState
    # Where the user allows access; only with ``needs_access``.
    install_url: str | None = None


def load_account(session: Session, user_id: uuid.UUID) -> CachedAccount | None:
    """The user's sign-in, or None when signed out. Database only."""
    row = session.execute(
        select(_account).where(_account.c.user_id == user_id)
    ).one_or_none()
    if row is None:
        return None
    coverage = row.coverage
    installations = None
    visibility = {}
    if coverage is not None:
        installations = tuple(
            Installation(
                id=raw["id"],
                owner=raw["owner"],
                owner_type=raw["owner_type"],
                selection=raw["selection"],
                repositories=frozenset(name.lower() for name in raw["repositories"]),
            )
            for raw in coverage["installations"]
        )
        visibility = {
            name: (entry["public"], datetime.fromisoformat(entry["checked_at"]))
            for name, entry in coverage["visibility"].items()
        }
    return CachedAccount(
        state="reconnect" if is_signed_out_for_good(row, utcnow()) else "connected",
        login=row.login,
        generation=row.generation,
        installations=installations,
        coverage_checked_at=row.coverage_checked_at,
        visibility=visibility,
    )


def coverage_of(
    account: CachedAccount, owner: str, name: str
) -> tuple[CoverageAnswer, Installation | None]:
    """Whether an installation reaches ``owner/name``, and that owner's installation."""
    if account.installations is None:
        return "unknown", None
    for installation in account.installations:
        if installation.owner.lower() == owner.lower():
            if (
                installation.selection == "all"
                or f"{owner}/{name}".lower() in installation.repositories
            ):
                return "covered", installation
            return "repo_not_selected", installation
    return "not_installed", None


def allow_url(answer: CoverageAnswer, installation: Installation | None) -> str:
    """Where the user lets the app reach a repository."""
    if answer == "repo_not_selected" and installation is not None:
        return github_api.manage_url(installation)
    return github_api.install_url()


def github_repository(url: str) -> tuple[str, str] | None:
    """``(owner, name)`` of a GitHub repository's URL; None for another host."""
    normal, _ = normalize_repo_url(url)
    if normal is None:
        return None
    parts = urlsplit(normal)
    if parts.hostname != (urlsplit(github_api.web_url()).hostname or ""):
        return None
    owner, _, name = parts.path.strip("/").partition("/")
    return (owner, name) if github_api.is_repository_name(owner, name) else None


def repository_state(
    account: CachedAccount | None,
    url: str | None,
    access: RepositoryAccess,
    *,
    confirmed: bool = True,
) -> RepositoryStanding:
    """Where one repository a plugin needs stands. Calls nothing.

    ``url`` None, or not ``confirmed`` by the owner: ``needs_choice``; except a
    url that isn't a GitHub repository, which is ``unsupported_host`` as it
    stands: there is nothing to confirm. Assumes GitHub is on; with it off there
    are no repository rows at all.
    """
    if url is None:
        return RepositoryStanding("needs_choice")
    repository = github_repository(url)
    if repository is None:
        return RepositoryStanding("unsupported_host")
    if not confirmed:
        return RepositoryStanding("needs_choice")
    if account is None:
        return RepositoryStanding("needs_sign_in")
    if account.state == "reconnect":
        return RepositoryStanding("needs_reconnect")
    answer, installation = coverage_of(account, *repository)
    if answer == "covered":
        return RepositoryStanding("ready")
    if answer == "unknown":
        return RepositoryStanding("unknown")
    if access == "read":
        seen = account.visibility.get("/".join(repository).lower())
        if seen is None or seen[0] is None:
            return RepositoryStanding("unknown")
        if seen[0]:
            return RepositoryStanding("ready")
    return RepositoryStanding("needs_access", allow_url(answer, installation))


# ── Reading from GitHub ─────────────────────────────────────────────────────

# Per process: the one read out for a user, and when a user's last one failed.
_reads: dict[uuid.UUID, asyncio.Task[None]] = {}
_failed_at: dict[uuid.UUID, float] = {}


class GitHubCoverageService:
    """Calls GitHub: callers hold no database connection."""

    @classmethod
    async def refresh(
        cls,
        user_id: uuid.UUID,
        *,
        read_urls: Iterable[str] = (),
        max_age: timedelta = REFRESH_AFTER,
        budget_seconds: float = ROUTE_BUDGET_SECONDS,
    ) -> None:
        """Bring the cached coverage up to date, waiting at most the budget.

        ``read_urls``: repositories needed for reading only; an uncovered one's
        visibility is read too. Nothing is called when the cache is younger than
        ``max_age``, when the user isn't signed in, or just after a failure.

        Raises:
            GitHubUnreachable: it could not be read (now, or moments ago), or not
                in time. GitHubReconnectNeeded, GitHubSignInNeeded, GitHubOff as
                ``GitHubTokenService.get_access``.
        """
        rechecked = False
        while True:
            task = _reads.get(user_id)
            joining = (
                task is not None
                and not task.done()
                and task.get_loop() is asyncio.get_running_loop()
            )
            if not joining:
                with core_db.create_session() as session:
                    account = load_account(session, user_id)
                repositories = _readable(read_urls)
                if account is None or account.state == "reconnect":
                    return
                if not _is_due(account, max_age) and not _visibility_due(
                    account, repositories
                ):
                    return
                failed_at = _failed_at.get(user_id)
                recent = time.monotonic() - REFRESH_AFTER.total_seconds()
                if failed_at is not None and failed_at > recent:
                    raise GitHubUnreachable()
                task = asyncio.create_task(cls._read(user_id, repositories, max_age))
                _reads[user_id] = task
                task.add_done_callback(lambda done: _read_done(user_id, done))
            assert task is not None
            try:
                async with asyncio.timeout(budget_seconds):
                    await asyncio.shield(task)
            except TimeoutError:
                raise GitHubUnreachable() from None
            # A read we joined was started for somebody else's needs: look once
            # more at our own (``read_urls``, ``max_age``).
            if not joining or rechecked:
                return
            rechecked = True

    @classmethod
    async def refresh_quietly(cls, user_id: uuid.UUID, **kwargs: Any) -> None:
        """:meth:`refresh`, leaving the cache as it was when it fails."""
        try:
            await cls.refresh(user_id, **kwargs)
        except GitHubError as exc:
            logger.info("GitHub coverage of user %s not read: %s", user_id, exc.code)

    @classmethod
    async def _read(
        cls, user_id: uuid.UUID, repositories: list[tuple[str, str]], max_age: timedelta
    ) -> None:
        try:
            async with asyncio.timeout(_READ_MAX_SECONDS):
                await cls._read_all(user_id, repositories, max_age)
        except (GitHubUnreachable, TimeoutError):
            now = time.monotonic()
            for key, at in list(_failed_at.items()):
                if now - at >= REFRESH_AFTER.total_seconds():
                    del _failed_at[key]
            _failed_at[user_id] = now
            raise GitHubUnreachable() from None

    @classmethod
    async def _read_all(
        cls, user_id: uuid.UUID, repositories: list[tuple[str, str]], max_age: timedelta
    ) -> None:
        access = await GitHubTokenService.get_access(user_id)
        try:
            await cls._read_with(user_id, access, repositories, max_age)
        except GitHubTokenRefused:
            # Revoked on github.com? Get a new token once; a second 401 is an
            # outage as far as we can tell, and the sign-in stays.
            access = await GitHubTokenService.replace_refused(user_id, access)
            try:
                await cls._read_with(user_id, access, repositories, max_age)
            except GitHubTokenRefused:
                raise GitHubUnreachable() from None

    @classmethod
    async def _read_with(
        cls,
        user_id: uuid.UUID,
        access: GitHubAccess,
        repositories: list[tuple[str, str]],
        max_age: timedelta,
    ) -> None:
        with core_db.create_session() as session:
            account = load_account(session, user_id)
        if account is None:
            return
        if _is_due(account, max_age):
            installations = []
            for found in await github_api.list_installations(access.token):
                names: list[Repository] = []
                if found.selection == "selected":
                    try:
                        names, _ = await github_api.list_installation_repositories(
                            access.token, found.id
                        )
                    except GitHubInstallationUnavailable:
                        continue  # One installation must not blank the account.
                installations.append(
                    {
                        "id": found.id,
                        "owner": found.owner,
                        "owner_type": found.owner_type,
                        "selection": found.selection,
                        "repositories": [name.full_name for name in names],
                    }
                )
            cls._store(user_id, access, installations=installations)
            with core_db.create_session() as session:
                account = load_account(session, user_id)
            if account is None:
                return
        for owner, name in _visibility_due(account, repositories):
            public: bool | None
            try:
                public = await github_api.is_public(access.token, owner, name)
            except GitHubUnreachable:
                public = None  # One repository must not fail the whole read.
            cls._store(user_id, access, visibility=(f"{owner}/{name}".lower(), public))

    @staticmethod
    def _store(
        user_id: uuid.UUID,
        access: GitHubAccess,
        *,
        installations: list[dict[str, Any]] | None = None,
        visibility: tuple[str, bool | None] | None = None,
    ) -> None:
        """Write what was read, unless the user signed in or out meanwhile."""
        mine = (
            _account.c.id == access.account_id,
            _account.c.user_id == user_id,
            _account.c.generation == access.generation,
        )
        now = utcnow()
        with core_db.create_session() as session:
            row = session.execute(
                select(_account.c.coverage).where(*mine).with_for_update()
            ).one_or_none()
            if row is None:
                session.rollback()
                return
            coverage = dict(row.coverage or {"installations": [], "visibility": {}})
            values: dict[str, Any] = {"coverage": coverage}
            if installations is not None:
                coverage["installations"] = installations
                values["coverage_checked_at"] = now
            if visibility is not None:
                name, public = visibility
                seen = dict(coverage["visibility"])
                kept = seen.get(name)
                if public is None and _still_kept(kept, now):
                    pass  # Keep GitHub's last answer, and when it gave it.
                else:
                    seen[name] = {"public": public, "checked_at": now.isoformat()}
                newest = sorted(seen.items(), key=lambda item: item[1]["checked_at"])
                coverage["visibility"] = dict(newest[-_MAX_VISIBILITY:])
            session.execute(update(_account).where(*mine).values(**values))
            session.commit()

    # ── The repository picker ───────────────────────────────────────────────

    @staticmethod
    async def _list(
        access: GitHubAccess, wanted: str
    ) -> tuple[list[AppInstallation], dict[str, Repository], bool]:
        """``(installations, repositories by lowercased name, truncated)``."""
        found: dict[str, Repository] = {}
        truncated = False
        try:
            async with asyncio.timeout(_LIST_MAX_SECONDS):
                installations = await github_api.list_installations(access.token)
                installations.sort(key=lambda item: item.owner.lower() != wanted)
                for installation in installations:
                    room = MAX_LISTED - len(found)
                    if room <= 0:
                        truncated = True
                        break
                    try:
                        repositories, more = await github_api.list_installation_repositories(
                            access.token, installation.id, room
                        )
                    except GitHubInstallationUnavailable:
                        continue
                    truncated = truncated or more
                    for repository in repositories:
                        found.setdefault(repository.full_name.lower(), repository)
        except TimeoutError:
            raise GitHubUnreachable() from None
        return installations, found, truncated

    @classmethod
    async def list_repositories(
        cls, user_id: uuid.UUID, *, owner: str | None, query: str | None, offset: int
    ) -> GitHubRepositoriesPublic:
        """A page of the repositories the user's installations reach, read now."""
        access = await GitHubTokenService.get_access(user_id)
        wanted = (owner or "").lower()
        try:
            installations, found, truncated = await cls._list(access, wanted)
        except GitHubTokenRefused:
            access = await GitHubTokenService.replace_refused(user_id, access)
            try:
                installations, found, truncated = await cls._list(access, wanted)
            except GitHubTokenRefused:
                raise GitHubUnreachable() from None

        needle = (query or "").strip().lower()
        matches = sorted(
            (item for name, item in found.items() if needle in name),
            key=lambda item: (
                item.owner.lower() != wanted,
                item.owner.lower(),
                item.name.lower(),
            ),
        )
        end = offset + PAGE_SIZE
        mine = next((item for item in installations if item.owner.lower() == wanted), None)
        return GitHubRepositoriesPublic(
            data=[
                GitHubRepositoryPublic(
                    url=f"{github_api.web_url()}/{item.full_name}",
                    owner=item.owner,
                    name=item.name,
                    private=item.private,
                )
                for item in matches[offset:end]
            ],
            next_cursor=str(end) if end < len(matches) else None,
            truncated=truncated,
            install_url=github_api.manage_url(mine)
            if mine is not None and mine.selection == "selected"
            else github_api.install_url(),
        )


def _still_kept(entry: dict[str, Any] | None, now: datetime) -> bool:
    """Whether a stored answer GitHub gave is young enough to outlive a failed read."""
    if entry is None or entry.get("public") is None:
        return False
    return now - datetime.fromisoformat(entry["checked_at"]) < VISIBILITY_KEPT_FOR


def _is_due(account: CachedAccount, max_age: timedelta) -> bool:
    return (
        account.installations is None
        or account.coverage_checked_at is None
        or utcnow() - account.coverage_checked_at >= max_age
    )


def _readable(urls: Iterable[str]) -> list[tuple[str, str]]:
    found = (github_repository(url) for url in urls)
    return [repository for repository in found if repository is not None]


def _visibility_due(
    account: CachedAccount, repositories: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    """The uncovered ones whose visibility is unknown or old."""
    due = []
    for owner, name in repositories:
        answer, _ = coverage_of(account, owner, name)
        seen = account.visibility.get(f"{owner}/{name}".lower())
        if answer != "covered" and (
            seen is None or utcnow() - seen[1] >= VISIBILITY_AFTER
        ):
            due.append((owner, name))
    return due


def _read_done(user_id: uuid.UUID, task: asyncio.Task[None]) -> None:
    if _reads.get(user_id) is task:
        del _reads[user_id]
    if not task.cancelled():
        task.exception()  # Retrieved: the caller may have stopped waiting.
