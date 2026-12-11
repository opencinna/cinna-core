"""Which GitHub repositories an agent's plugins need, and which its owner allowed.

:func:`turn_payload` tells the agent's environment about them before a turn.

Database only: nothing here calls GitHub, so a turn may use all of it. The GitHub
half of a repository's state comes from the cached sign-in (``load_account``).

For the code that hands out tokens: :func:`agent_repositories`,
:func:`repository_grant`, :func:`declares_repositories` and :func:`standing_of`.
Whether the owner is the one running the agent is ``run_gate``'s question.
"""
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import update
from sqlalchemy.orm import selectinload
from sqlmodel import Session, col, select

from app.core.config import settings
from app.models.agents.agent import Agent
from app.models.github.github_account import GitHubAccount
from app.models.plugins.llm_plugin import AgentPluginLink, PluginSource
from app.services.agents import run_gate
from app.services.github.coverage_service import (
    CachedAccount,
    RepositoryAccess,
    RepositoryStanding,
    github_repository,
    load_account,
    repository_state,
)
from app.services.github.token_service import noreply_email
from app.services.plugins.plugin_needs import clean_needs

#: A catalog skill declares no repositories.
NEEDING_SOURCES = (PluginSource.marketplace, PluginSource.bundle)


@dataclass(frozen=True)
class PluginRepository:
    """One repository an installed plugin needs."""

    link_id: uuid.UUID
    plugin_name: str | None
    marketplace_name: str | None
    role: str
    #: The one the plugin sets, else the one the owner chose. None: not chosen.
    url: str | None
    #: The plugin's suggested account; only when the owner chooses.
    owner: str | None
    #: What the plugin asks for.
    access: RepositoryAccess
    description: str | None
    #: The plugin sets the url; the owner can only confirm it.
    fixed: bool
    #: The owner chose or confirmed exactly this, with this access.
    confirmed: bool

    @property
    def full_name(self) -> str | None:
        """``owner/name``; None when not chosen or not on GitHub."""
        repository = github_repository(self.url) if self.url else None
        return "/".join(repository) if repository else None


@dataclass(frozen=True)
class RepositoryGrant:
    """What an agent's plugins and its owner say about one repository."""

    #: The widest access a plugin declares; None: no plugin needs it.
    declared: RepositoryAccess | None = None
    #: The widest access the owner confirmed; None: not confirmed.
    confirmed: RepositoryAccess | None = None


def github_enabled() -> bool:
    return bool(settings.GITHUB_APP_CLIENT_ID)


# ── Needs ───────────────────────────────────────────────────────────────────


def link_needs(link: AgentPluginLink) -> dict[str, list[dict[str, Any]]] | None:
    """What the installed version of a plugin needs; None when not known.

    An install from before needs were frozen reads them off the live row, as long
    as that still describes the bytes installed.
    """
    if link.snapshot_needs is not None:
        return clean_needs(link.snapshot_needs)
    plugin = link.plugin if link.source == PluginSource.marketplace else None
    if (
        plugin is None
        or plugin.archive_sha256 is None
        or plugin.archive_sha256 != link.installed_archive_sha256
    ):
        return None
    return clean_needs(plugin.components)


def freeze_needs(session: Session, agent_id: uuid.UUID) -> None:
    """Keep the needs of the agent's installs that have none kept. Doesn't commit."""
    links = session.exec(
        select(AgentPluginLink).where(
            AgentPluginLink.agent_id == agent_id,
            AgentPluginLink.source == PluginSource.marketplace,
            col(AgentPluginLink.snapshot_needs).is_(None),
        )
    ).all()
    for link in links:
        needs = link_needs(link)
        if needs is None:
            continue
        # Unless an update got there first.
        session.execute(
            update(AgentPluginLink)
            .where(
                col(AgentPluginLink.id) == link.id,
                col(AgentPluginLink.snapshot_needs).is_(None),
                col(AgentPluginLink.installed_archive_sha256)
                == link.installed_archive_sha256,
            )
            .values(snapshot_needs=needs)
        )


def is_installed(link: AgentPluginLink) -> bool:
    """Whether the link is a plugin the agent really has, as the manifest says.

    A marketplace plugin whose entry was deleted (``plugin_id`` NULL) or that
    this platform can't install (``supported`` False) is left out of the
    environment's manifest, so it needs nothing.
    """
    if link.source != PluginSource.marketplace:
        return True
    return link.plugin is not None and bool(link.plugin.supported)


def needing_links(
    session: Session,
    agent_id: uuid.UUID,
    *,
    link_id: uuid.UUID | None = None,
    enabled_only: bool = True,
    lock: bool = False,
) -> list[AgentPluginLink]:
    """The agent's plugins that can have needs and are installed, oldest first.

    The one predicate of the checklist, the owner's choices and whatever hands
    out tokens. ``lock`` takes the rows ``FOR UPDATE`` (the plugin rows aren't).
    """
    query = (
        select(AgentPluginLink)
        .where(
            AgentPluginLink.agent_id == agent_id,
            col(AgentPluginLink.source).in_(NEEDING_SOURCES),
        )
        .options(selectinload(AgentPluginLink.plugin))  # type: ignore[arg-type]
        .order_by(col(AgentPluginLink.created_at), col(AgentPluginLink.id))
    )
    if enabled_only:
        query = query.where(col(AgentPluginLink.disabled).is_(False))
    if link_id is not None:
        query = query.where(AgentPluginLink.id == link_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return [link for link in session.exec(query).all() if is_installed(link)]


def enabled_links(session: Session, agent_id: uuid.UUID) -> list[AgentPluginLink]:
    """The agent's switched-on plugins that can have needs, oldest first."""
    return needing_links(session, agent_id)


# ── Repositories ────────────────────────────────────────────────────────────


def link_repositories(link: AgentPluginLink) -> list[PluginRepository]:
    """The repositories one plugin needs, as its owner has bound them so far."""
    bindings = link.repo_bindings if isinstance(link.repo_bindings, dict) else {}
    found = []
    for need in (link_needs(link) or {}).get("repositories", []):
        fixed = need["url"] is not None
        bound_url, bound_access = _binding(bindings.get(need["role"]))
        # The plugin now sets another repository than the one confirmed.
        if fixed and (bound_url or "").lower() != need["url"].lower():
            bound_url = bound_access = None
        confirmed = bound_access is not None and (
            need["access"] == "read" or bound_access == "write"
        )
        found.append(
            PluginRepository(
                link_id=link.id,
                plugin_name=link.snapshot_plugin_name,
                marketplace_name=link.snapshot_marketplace_name,
                role=need["role"],
                url=need["url"] or bound_url,
                owner=need["owner"],
                access=need["access"],
                description=need["description"],
                fixed=fixed,
                confirmed=confirmed,
            )
        )
    return found


def _binding(raw: Any) -> tuple[str | None, RepositoryAccess | None]:
    if not isinstance(raw, dict):
        return None, None
    url, access = raw.get("url"), raw.get("access")
    if not isinstance(url, str) or access not in ("read", "write"):
        return None, None
    return url, access


def agent_repositories(session: Session, agent_id: uuid.UUID) -> list[PluginRepository]:
    """Every repository the agent's switched-on plugins need. Empty with GitHub off."""
    if not github_enabled():
        return []
    return [
        repository
        for link in enabled_links(session, agent_id)
        for repository in link_repositories(link)
    ]


def declares_repositories(session: Session, agent_id: uuid.UUID) -> bool:
    """Whether a switched-on plugin needs a repository, confirmed or not."""
    return bool(agent_repositories(session, agent_id))


def repository_grant(
    session: Session, agent_id: uuid.UUID, full_name: str
) -> RepositoryGrant:
    """What is declared and confirmed for ``owner/name`` (any letter case)."""
    wanted = full_name.lower()
    mine = [
        repository
        for repository in agent_repositories(session, agent_id)
        if (repository.full_name or "").lower() == wanted
    ]
    return RepositoryGrant(
        declared=_widest(repository.access for repository in mine),
        confirmed=_widest(
            repository.access for repository in mine if repository.confirmed
        ),
    )


def _widest(accesses: Iterable[RepositoryAccess]) -> RepositoryAccess | None:
    found = set(accesses)
    if not found:
        return None
    return "write" if "write" in found else "read"


def standing_of(
    account: CachedAccount | None, repository: PluginRepository
) -> RepositoryStanding:
    """Where a repository stands, ``account`` being the agent owner's sign-in."""
    return repository_state(
        account, repository.url, repository.access, confirmed=repository.confirmed
    )


# ── What a turn is told ─────────────────────────────────────────────────────


def turn_payload(session: Session, agent: Agent) -> dict[str, Any]:
    """``session_state["plugin_repos"]``: the repositories as they stand, for the
    environment to write where the agent's scripts look (``CINNA_REPOS_FILE``).

    While somebody else is running the agent, no repository is named: the file is
    one per container.
    """
    repositories = agent_repositories(session, agent.id)
    if not repositories:
        return {"enabled": False}
    if run_gate.is_someone_else_running(agent.id):
        return {"enabled": True, "git_identity": None, "repositories": []}
    account = load_account(session, agent.owner_id)
    return {
        "enabled": True,
        "git_identity": _git_identity(session, agent.owner_id),
        "repositories": [
            _turn_entry(account, repository) for repository in repositories
        ],
    }


def _turn_entry(
    account: CachedAccount | None, repository: PluginRepository
) -> dict[str, Any]:
    # A choice that no longer counts (the plugin asks for more) is made again.
    url = repository.url if repository.fixed or repository.confirmed else None
    owner = name = path = None
    if url is not None:
        # Normalised when it was stored: https://<host>/<owner>/<name>.
        owner, name = url.split("/")[3:5]
        path = f"app-data/repos/{owner}__{name}"
    return {
        "plugin": "@".join(
            filter(None, (repository.plugin_name, repository.marketplace_name))
        ),
        "role": repository.role,
        "url": url,
        "owner": owner,
        "name": name,
        "access": repository.access,
        "path": path,
        "status": standing_of(account, repository).state,
    }


def _git_identity(session: Session, owner_id: uuid.UUID) -> dict[str, str] | None:
    """Whose commits the owner's agents make; None when signed out of GitHub."""
    row = session.exec(
        select(GitHubAccount.name, GitHubAccount.login, GitHubAccount.github_user_id)
        .where(GitHubAccount.user_id == owner_id)
    ).first()
    if row is None:
        return None
    name, login, github_user_id = row
    return {"name": name or login, "email": noreply_email(github_user_id, login)}
