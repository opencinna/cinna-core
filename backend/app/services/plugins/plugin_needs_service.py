"""What an agent's plugins still need before they work: the "Finish setup" checklist."""
import asyncio
import uuid
from collections.abc import Iterable

from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlmodel import Session
from starlette.concurrency import run_in_threadpool

from app.models import (
    AddonPublic,
    Agent,
    AgentPluginLink,
    AgentPluginNeedsPublic,
    PluginMcpSignInPublic,
    PluginNeedsGitHub,
    PluginNeedsItem,
    PluginNeedsRepository,
    User,
)
from app.services.agents import run_gate
from app.services.agents.addons_service import AddonsService
from app.services.github.coverage_service import (
    CachedAccount,
    GitHubCoverageService,
    github_repository,
    load_account,
)
from app.services.plugins import plugin_mcp_service
from app.services.plugins.plugin_mcp_service import PluginMcpService, SignIn
from app.services.plugins.plugin_needs import normalize_repo_url
from app.services.plugins.plugin_needs_errors import PluginNeedsError
from app.services.plugins.plugin_repositories import (
    PluginRepository,
    agent_repositories,
    enabled_links,
    freeze_needs,
    github_enabled,
    link_needs,
    link_repositories,
    needing_links,
    standing_of,
)

# What the user can do something about. Anything else never holds the checklist.
_USER_STEPS = {"needs_choice", "needs_sign_in", "needs_reconnect", "needs_access"}


def _invalid_url() -> PluginNeedsError:
    return PluginNeedsError(
        422,
        "invalid_url",
        "Enter a GitHub repository, like https://github.com/owner/repo.",
    )


class PluginNeedsService:
    # ── Reading ─────────────────────────────────────────────────────────────

    @classmethod
    async def refresh(cls, session: Session, agent: Agent, user: User) -> None:
        """Bring the cached answers up to date before a read.

        Commits ``session``, so that no connection is held while GitHub and the
        plugins' MCP servers are asked: read everything again afterwards, the
        agent included. One that can't be reached leaves the answers as they were.
        Only the owner's own reads ask.
        """
        owner_id, read_urls, mcp_urls = await run_in_threadpool(
            cls._freeze_and_collect, session, agent, user
        )
        asked = [plugin_mcp_service.refresh_probes(owner_id, mcp_urls)]
        if read_urls is not None:
            asked.append(
                GitHubCoverageService.refresh_quietly(owner_id, read_urls=read_urls)
            )
        await asyncio.gather(*asked)

    @staticmethod
    def _freeze_and_collect(
        session: Session, agent: Agent, user: User
    ) -> tuple[uuid.UUID, list[str] | None, list[str]]:
        """Freeze the needs; ``(owner, repositories to read, MCP servers to ask)``.

        None for the repositories: GitHub isn't asked.
        """
        agent_id, owner_id = agent.id, agent.owner_id
        is_owner = owner_id == user.id
        freeze_needs(session, agent_id)
        session.flush()
        confirmed = [
            repository
            for repository in (agent_repositories(session, agent_id) if is_owner else [])
            if repository.confirmed and repository.url
        ]
        mcp_urls = plugin_mcp_service.urls_to_probe(session, agent_id) if is_owner else []
        session.commit()
        read_urls = [
            repository.url
            for repository in confirmed
            if repository.url and repository.access == "read"
        ]
        return owner_id, read_urls if confirmed else None, mcp_urls

    @classmethod
    def checklist(
        cls, session: Session, agent: Agent, user: User
    ) -> AgentPluginNeedsPublic:
        """Every plugin of ``agent`` that needs something. Database only."""
        account = _account(session, agent)
        is_owner = agent.owner_id == user.id
        links = {link.id: link for link in enabled_links(session, agent.id)}
        sign_ins = _sign_ins(session, agent, links.values())
        items = [
            _item(row, links[row.link.id], account, sign_ins, is_owner=is_owner)
            for row in AddonsService.build(session, agent, user).addons
            if row.link is not None and row.link.id in links
        ]
        items = [
            item for item in items if item.credentials or item.repositories or item.mcp
        ]
        # What a superuser doesn't see of it counts too.
        wants_sign_in = any(item.repositories for item in items) or any(
            plugin_mcp_service.checklist_rows(links[item.link_id], sign_ins, is_owner=True)[1]
            for item in items
        )
        return AgentPluginNeedsPublic(
            github=PluginNeedsGitHub(
                enabled=github_enabled(),
                state=account.state if account else "signed_out",
                login=account.login if account and is_owner else None,
                closed_at=agent.outsider_ran_at if wants_sign_in else None,
            ),
            plugins=items,
        )

    @classmethod
    def plugin(
        cls, session: Session, agent: Agent, user: User, link_id: uuid.UUID
    ) -> PluginNeedsItem:
        """One plugin's row, also when nothing is needed. Database only."""
        link = _link(session, agent.id, link_id)
        for row in AddonsService.build(session, agent, user).addons:
            if row.link is not None and row.link.id == link_id:
                return _item(
                    row,
                    link,
                    _account(session, agent),
                    _sign_ins(session, agent, [link]),
                    is_owner=agent.owner_id == user.id,
                )
        raise _plugin_not_found()

    # ── The owner's decisions ───────────────────────────────────────────────

    @staticmethod
    def require_owner(agent: Agent, user: User) -> None:
        if agent.owner_id != user.id:
            raise PluginNeedsError(
                403, "owner_only", "Only the agent's owner can do this."
            )

    @classmethod
    def bind_repository(
        cls,
        session: Session,
        agent: Agent,
        user: User,
        link_id: uuid.UUID,
        role: str,
        url: str | None,
        access: str | None,
    ) -> None:
        """Choose or confirm the repository of ``role``; None clears it. Commits.

        ``access`` is what the owner was shown the plugin asks for: when the
        plugin asks for something else by now, 409 ``changed``.
        """
        cls.require_owner(agent, user)
        # Locked: two roles of one plugin are often confirmed at the same moment.
        link = _link(session, agent.id, link_id, lock=True)
        if link.snapshot_needs is None:
            link.snapshot_needs = link_needs(link)
        declared = {need.role: need for need in link_repositories(link)}
        need = declared.get(role)
        if need is None:
            raise PluginNeedsError(
                404,
                "unknown_role",
                f"This plugin doesn't ask for a repository named '{role}'.",
            )
        bindings = {
            bound: binding
            for bound, binding in (link.repo_bindings or {}).items()
            if bound in declared
        }
        if url is None:
            bindings.pop(role, None)
        else:
            if access != need.access:
                raise PluginNeedsError(
                    409,
                    "changed",
                    "The plugin changed what it asks for. Check it and try again.",
                )
            bindings[role] = {"url": _wanted_url(need, url), "access": need.access}
        link.repo_bindings = bindings or None
        session.add(link)
        session.commit()

    @classmethod
    async def start_mcp_sign_in(
        cls, session: Session, agent: Agent, user: User, link_id: uuid.UUID, server: str
    ) -> PluginMcpSignInPublic:
        """Begin the owner's sign-in to a plugin's MCP server. Commits ``session``."""
        user_id, url = await run_in_threadpool(
            cls._mcp_server, session, agent, user, link_id, server, managed=True
        )
        assert url is not None
        return await PluginMcpService.start_sign_in(user_id, server, url)

    @classmethod
    async def end_mcp_sign_in(
        cls, session: Session, agent: Agent, user: User, link_id: uuid.UUID, server: str
    ) -> None:
        """Sign the owner out of a plugin's MCP server. Commits."""
        user_id, url = await run_in_threadpool(
            cls._mcp_server, session, agent, user, link_id, server, managed=False
        )
        if url is not None:
            await PluginMcpService.sign_out(session, user_id, url)

    @classmethod
    def _mcp_server(
        cls,
        session: Session,
        agent: Agent,
        user: User,
        link_id: uuid.UUID,
        server: str,
        *,
        managed: bool,
    ) -> tuple[uuid.UUID, str | None]:
        """``(the owner, the server's url)``. Commits, so no connection is held."""
        cls.require_owner(agent, user)
        user_id = user.id
        link = _link(session, agent.id, link_id)
        if managed:
            url: str | None = PluginMcpService.managed_url(
                session, user_id, link, server
            )
        else:
            url = PluginMcpService.server(link, server).url
        session.commit()
        return user_id, url

    @classmethod
    def allow_again(cls, session: Session, agent: Agent, user: User) -> None:
        """Let the agent's plugins use the owner's sign-ins again. Commits."""
        cls.require_owner(agent, user)
        if not run_gate.allow_again(session, agent):
            raise PluginNeedsError(
                409,
                "run_live",
                "Someone else is still using this agent. "
                "Try again when that has finished.",
            )


def _wanted_url(need: PluginRepository, url: str) -> str:
    """The url to store for ``need``, or why ``url`` can't be."""
    wanted, _ = normalize_repo_url(url.strip())
    if wanted is None:
        raise _invalid_url()
    if need.fixed:
        if need.url is None or wanted.lower() != need.url.lower():
            raise PluginNeedsError(
                422, "fixed_repository", "The plugin sets this repository itself."
            )
        return need.url
    if github_repository(wanted) is None:
        raise _invalid_url()
    return wanted


def _plugin_not_found() -> PluginNeedsError:
    return PluginNeedsError(404, "plugin_not_found", "Plugin link not found")


def _link(
    session: Session, agent_id: uuid.UUID, link_id: uuid.UUID, *, lock: bool = False
) -> AgentPluginLink:
    """The agent's installed plugin ``link_id``, switched on or not."""
    if lock:
        # Never wait long on a row somebody else holds: the worker is shared.
        session.execute(text("SET LOCAL lock_timeout = '5s'"))
    try:
        links = needing_links(
            session, agent_id, link_id=link_id, enabled_only=False, lock=lock
        )
    except OperationalError as exc:
        session.rollback()
        if getattr(exc.orig, "pgcode", None) != "55P03":
            raise
        raise PluginNeedsError(
            409, "busy", "This is being changed just now. Try again in a moment."
        ) from None
    if not links:
        raise _plugin_not_found()
    return links[0]


def _account(session: Session, agent: Agent) -> CachedAccount | None:
    return load_account(session, agent.owner_id) if github_enabled() else None


def _sign_ins(
    session: Session, agent: Agent, links: Iterable[AgentPluginLink]
) -> dict[str, SignIn]:
    if not plugin_mcp_service.mcp_enabled():
        return {}
    needs = [n for link in links for n in plugin_mcp_service.link_servers(link)]
    return plugin_mcp_service.load_sign_ins(session, agent.owner_id, needs)


def _item(
    row: AddonPublic,
    link: AgentPluginLink,
    account: CachedAccount | None,
    sign_ins: dict[str, SignIn],
    *,
    is_owner: bool,
) -> PluginNeedsItem:
    repositories = [
        _repository(need, account, is_owner=is_owner)
        for need in (link_repositories(link) if github_enabled() else [])
    ]
    mcp, _ = plugin_mcp_service.checklist_rows(link, sign_ins, is_owner=is_owner)
    waiting = any(need.status in _USER_STEPS for need in [*repositories, *mcp])
    return PluginNeedsItem(
        link_id=link.id,
        plugin=f"{row.name}@{row.marketplace_name}" if row.marketplace_name else row.name,
        title=row.display_name,
        ready=not row.credential_issues and not waiting,
        credentials=row.credential_issues,
        repositories=repositories,
        mcp=mcp,
    )


def _repository(
    need: PluginRepository, account: CachedAccount | None, *, is_owner: bool
) -> PluginNeedsRepository:
    row = PluginNeedsRepository(
        role=need.role,
        access=need.access,
        description=need.description,
        fixed=need.fixed,
        status="unknown",
    )
    if not is_owner:
        return row
    standing = standing_of(account, need)
    row.status = standing.state
    row.install_url = standing.install_url
    # A choice that no longer counts (the plugin asks for more) is made again.
    row.url = need.url if need.fixed or need.confirmed else None
    row.owner = row.url.split("/")[3] if row.url else need.owner
    return row
