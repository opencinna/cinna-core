"""Signing in to the MCP servers a user's plugins need.

Cinna manages a server only when the plugin lists it and it wants a sign-in that
an agent can't make (``is_managed``). Every other server is left as the plugin
set it up. ``PLUGIN_MCP_ENABLED`` switches it all off.
"""
import asyncio
import json
import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import and_, or_, update
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Session, col, select
from starlette.concurrency import run_in_threadpool

from app.core import db as core_db
from app.core import security
from app.core.config import settings
from app.models.agents.agent import Agent
from app.models.credentials.credential import Credential, CredentialType
from app.models.plugins.llm_plugin import AgentPluginLink, PluginMcpNeed
from app.models.plugins.plugin_mcp_connection import PluginMcpConnection, PluginMcpProbe
from app.models.plugins.plugin_needs import PluginMcpSignInPublic, PluginNeedsMcpServer
from app.services.mcp_providers import mcp_oauth_http
from app.services.mcp_providers.mcp_oauth_http import MCPProviderOAuthError
from app.services.mcp_providers.mcp_provider_oauth_service import (
    MCPProviderOAuthService,
    OAuthStart,
)
from app.services.plugins.plugin_mcp_tokens import is_signed_in, sign_in_data, url_hash
from app.services.plugins.plugin_needs import is_server_name
from app.services.plugins.plugin_needs_errors import PluginNeedsError
from app.services.plugins.plugin_repositories import enabled_links, link_needs
from app.utils import create_task_with_error_logging

logger = logging.getLogger(__name__)

# How long a read of the checklist waits for servers that haven't been asked yet.
PROBE_WAIT_SECONDS = 5.0
# A server that gave no clear answer is asked again after this long.
PROBE_AGAIN_AFTER = timedelta(minutes=10)
# An open one may come to want a sign-in.
PROBE_OPEN_AGAIN_AFTER = timedelta(hours=24)
MAX_PROBES_PER_READ = 10

SIGN_IN_UNAVAILABLE = "Cinna could not start the sign-in for this server."
NO_CLOUD_SIGN_IN = "Cinna can't sign in to this server from the cloud yet."

# Probes out now: the loop keeps only weak references to its tasks.
_probes: set[asyncio.Task[Any]] = set()


@dataclass(frozen=True)
class SignIn:
    """What is known of one user and one server."""

    probe: str = "unknown"
    signed_in: bool = False
    error: str | None = None


@dataclass(frozen=True)
class ServerState:
    status: Literal["ready", "needs_sign_in", "error"]
    message: str | None = None
    #: Cinna signs in to it, and stands between it and the agent.
    managed: bool = False


def mcp_enabled() -> bool:
    return settings.PLUGIN_MCP_ENABLED


# ── What a plugin needs ─────────────────────────────────────────────────────


def link_servers(link: AgentPluginLink) -> list[PluginMcpNeed]:
    """The MCP servers one installed plugin can't work without, as frozen."""
    needs = (link_needs(link) or {}).get("mcp", [])
    # A name frozen before names were checked is ignored, not an error.
    return [
        need
        for need in (PluginMcpNeed.model_validate(item) for item in needs)
        if is_server_name(need.server)
    ]


def _may_be_managed(need: PluginMcpNeed) -> bool:
    """A server only Cinna could sign in to, if it wants a sign-in at all."""
    return (
        need.transport == "http"
        and need.url is not None
        and need.auth in ("none", "oauth")
        # ``None``: not known, so the plugin may well sign in by itself.
        and need.headers is False
    )


def _wants_probe(need: PluginMcpNeed) -> bool:
    return _may_be_managed(need) and need.auth == "none"


def state_of(need: PluginMcpNeed, sign_in: SignIn) -> ServerState:
    """Where one server stands. ``sign_in`` is the agent owner's."""
    if not _may_be_managed(need):
        unsupported = (
            need.transport == "sse" and need.auth == "oauth" and need.headers is False
        )
        return ServerState("ready", NO_CLOUD_SIGN_IN if unsupported else None)
    if need.auth == "none" and sign_in.probe != "oauth":
        return ServerState("ready")
    if sign_in.signed_in:
        return ServerState("ready", managed=True)
    if sign_in.error:
        return ServerState("error", sign_in.error, managed=True)
    return ServerState("needs_sign_in", managed=True)


def load_sign_ins(
    session: Session, user_id: uuid.UUID, needs: Iterable[PluginMcpNeed]
) -> dict[str, SignIn]:
    """What is known of the user and each server, by url. Database only."""
    urls = {need.url for need in needs if need.url and _may_be_managed(need)}
    if not urls:
        return {}
    rows = session.exec(
        select(PluginMcpConnection, Credential)
        .outerjoin(
            Credential,
            and_(
                col(Credential.id) == PluginMcpConnection.credential_id,
                col(Credential.owner_id) == user_id,
            ),
        )
        .where(
            PluginMcpConnection.user_id == user_id,
            col(PluginMcpConnection.url_hash).in_([url_hash(url) for url in urls]),
        )
    ).all()
    return {
        connection.server_url: SignIn(
            probe=connection.probe,
            signed_in=is_signed_in(sign_in_data(credential)),
            error=connection.error,
        )
        for connection, credential in rows
    }


def checklist_rows(
    link: AgentPluginLink, sign_ins: dict[str, SignIn], *, is_owner: bool
) -> tuple[list[PluginNeedsMcpServer], bool]:
    """One plugin's rows, and whether Cinna manages one of its servers."""
    rows, any_managed = [], False
    for need in link_servers(link) if mcp_enabled() else []:
        state = state_of(need, sign_ins.get(need.url or "", SignIn()))
        any_managed = any_managed or state.managed
        row = PluginNeedsMcpServer(
            server=need.server, description=need.description, status="unknown"
        )
        if is_owner:
            row.status, row.message = state.status, state.message
            if state.managed and need.url:
                row.sign_in_host = mcp_oauth_http.display_host(need.url) or None
        rows.append(row)
    return rows, any_managed


def manifest_entry(
    link: AgentPluginLink, sign_ins: dict[str, SignIn]
) -> dict[str, dict[str, str]]:
    """What the environment does with one plugin's servers: those Cinna manages,
    reached through it, or hidden from the agent while nobody is signed in."""
    found = {}
    for need in link_servers(link):
        state = state_of(need, sign_ins.get(need.url or "", SignIn()))
        if state.managed:
            mode = "proxy" if state.status == "ready" else "hidden"
            found[need.server] = {"mode": mode, "link_id": str(link.id)}
    return found


def manifest_entries(
    session: Session, agent_id: uuid.UUID
) -> dict[uuid.UUID, dict[str, dict[str, str]]]:
    """:func:`manifest_entry` of every switched-on plugin that has one, by link."""
    agent = session.get(Agent, agent_id) if mcp_enabled() else None
    if agent is None:
        return {}
    links = enabled_links(session, agent_id)
    needs = [need for link in links for need in link_servers(link)]
    sign_ins = load_sign_ins(session, agent.owner_id, needs)
    entries = {link.id: manifest_entry(link, sign_ins) for link in links}
    return {link_id: entry for link_id, entry in entries.items() if entry}


# ── Asking a server whether it wants a sign-in ──────────────────────────────


def urls_to_probe(session: Session, agent_id: uuid.UUID) -> list[str]:
    if not mcp_enabled():
        return []
    needs = [n for link in enabled_links(session, agent_id) for n in link_servers(link)]
    return list(dict.fromkeys(n.url for n in needs if n.url and _wants_probe(n)))


async def refresh_probes(user_id: uuid.UUID, urls: list[str]) -> None:
    """Ask the servers that are due, for at most ``PROBE_WAIT_SECONDS``.

    A slower one is still waited for, but not by the caller, who holds no
    database connection.
    """
    # Database work: not on the event loop.
    due = await run_in_threadpool(_claim_probes, user_id, urls) if urls else []
    tasks = [asyncio.create_task(_probe(user_id, url)) for url in due]
    for task in tasks:
        _probes.add(task)
        task.add_done_callback(_probe_done)
    if tasks:
        await asyncio.wait(tasks, timeout=PROBE_WAIT_SECONDS)


def _claim_probes(user_id: uuid.UUID, urls: list[str]) -> list[str]:
    """The servers to ask now; nobody else will for a while, whatever happens."""
    now = datetime.now(UTC)
    probe, at = col(PluginMcpConnection.probe), col(PluginMcpConnection.probed_at)
    due = or_(
        and_(
            probe.in_(["unknown", "unsupported"]),
            or_(at.is_(None), at < now - PROBE_AGAIN_AFTER),
        ),
        and_(probe == "open", at < now - PROBE_OPEN_AGAIN_AFTER),
    )
    claimed: list[str] = []
    with core_db.create_session() as session:
        for url in urls:
            if len(claimed) >= MAX_PROBES_PER_READ:
                break
            row = session.execute(
                insert(PluginMcpConnection)
                .values(
                    id=uuid.uuid4(),
                    user_id=user_id,
                    server_url=url,
                    url_hash=url_hash(url),
                    probe="unknown",
                    probed_at=now,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_update(
                    constraint="uq_plugin_mcp_connection_user_url",
                    set_={"probed_at": now},
                    where=due,
                )
                .returning(col(PluginMcpConnection.id))
            ).first()
            if row is not None:
                claimed.append(url)
        session.commit()
    return claimed


async def _probe(user_id: uuid.UUID, url: str) -> None:
    answer = await mcp_oauth_http.ask(url)
    found: PluginMcpProbe = "open" if answer.kind == "open" else "unknown"
    if answer.kind == "challenge":
        try:
            await mcp_oauth_http.discover(url, answer)
            found = "oauth"
        except MCPProviderOAuthError:
            found = "unsupported"
    with core_db.create_session() as session:
        session.execute(
            update(PluginMcpConnection)
            .where(
                col(PluginMcpConnection.user_id) == user_id,
                col(PluginMcpConnection.url_hash) == url_hash(url),
                # Kept for good.
                col(PluginMcpConnection.probe) != "oauth",
            )
            .values(probe=found, updated_at=datetime.now(UTC))
        )
        session.commit()


def _probe_done(task: asyncio.Task[Any]) -> None:
    _probes.discard(task)
    if not task.cancelled() and (exc := task.exception()) is not None:
        logger.error("Probing an MCP server failed: %s", type(exc).__name__)


# ── Signing in and out ──────────────────────────────────────────────────────


class PluginMcpService:
    """The owner's sign-in. The caller has checked that ``link`` is theirs."""

    @staticmethod
    def server(link: AgentPluginLink, server: str) -> PluginMcpNeed:
        for need in link_servers(link):
            if need.server == server:
                return need
        raise PluginNeedsError(
            404, "unknown_server", f"This plugin has no MCP server named '{server}'."
        )

    @classmethod
    def managed_url(
        cls, session: Session, user_id: uuid.UUID, link: AgentPluginLink, server: str
    ) -> str:
        """The url of a server Cinna signs in to. Database only."""
        need = cls.server(link, server)
        sign_ins = load_sign_ins(session, user_id, [need]) if mcp_enabled() else {}
        state = state_of(need, sign_ins.get(need.url or "", SignIn()))
        if not mcp_enabled() or not state.managed or need.url is None:
            raise PluginNeedsError(
                409, "not_needed", "This server doesn't need a sign-in."
            )
        return need.url

    @classmethod
    async def start_sign_in(
        cls, user_id: uuid.UUID, server: str, url: str
    ) -> PluginMcpSignInPublic:
        """Where the user's browser goes to sign in to ``url``.

        Calls the server: the caller holds no database connection.
        """
        data = await run_in_threadpool(cls._stored_data, user_id, url)
        try:
            start = await MCPProviderOAuthService.start(url, data, one_site=True)
            sign_in_host = mcp_oauth_http.display_host(
                start.metadata["authorization_endpoint"]
            )
            server_host = mcp_oauth_http.display_host(url)
            if not sign_in_host or not server_host:
                raise MCPProviderOAuthError("The server's address is not valid.")
        except MCPProviderOAuthError as exc:
            logger.info("A plugin MCP sign-in could not start: %s", exc.message)
            await run_in_threadpool(cls._record_failure, user_id, url)
            raise PluginNeedsError(
                502, "sign_in_unavailable", SIGN_IN_UNAVAILABLE
            ) from None
        credential_id, data = await run_in_threadpool(
            cls._record_start, user_id, server, start
        )
        return PluginMcpSignInPublic(
            authorize_url=MCPProviderOAuthService.authorize_url(
                data, start, credential_id, user_id
            ),
            sign_in_host=sign_in_host,
            server_host=server_host,
            cross_site=not mcp_oauth_http.related_hosts(
                mcp_oauth_http.raw_host(start.metadata["authorization_endpoint"]),
                mcp_oauth_http.raw_host(url),
            ),
            credential_id=credential_id,
        )

    @staticmethod
    def _connection(
        session: Session, user_id: uuid.UUID, url: str, *, lock: bool = False
    ) -> PluginMcpConnection | None:
        query = (
            select(PluginMcpConnection)
            .where(
                PluginMcpConnection.user_id == user_id,
                PluginMcpConnection.url_hash == url_hash(url),
            )
            .execution_options(populate_existing=True)
        )
        return session.exec(query.with_for_update() if lock else query).first()

    @classmethod
    def _locked_connection(
        cls, session: Session, user_id: uuid.UUID, url: str
    ) -> PluginMcpConnection:
        now = datetime.now(UTC)
        session.execute(
            insert(PluginMcpConnection)
            .values(
                id=uuid.uuid4(),
                user_id=user_id,
                server_url=url,
                url_hash=url_hash(url),
                probe="unknown",
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(constraint="uq_plugin_mcp_connection_user_url")
        )
        connection = cls._connection(session, user_id, url, lock=True)
        assert connection is not None
        return connection

    @classmethod
    def _stored_data(cls, user_id: uuid.UUID, url: str) -> dict[str, Any]:
        with core_db.create_session() as session:
            connection = cls._connection(session, user_id, url)
            credential = _credential(session, connection)
            return {"oauth_resource": url, **sign_in_data(credential)}

    @classmethod
    def _record_failure(cls, user_id: uuid.UUID, url: str) -> None:
        with core_db.create_session() as session:
            connection = cls._locked_connection(session, user_id, url)
            connection.error = SIGN_IN_UNAVAILABLE
            connection.updated_at = datetime.now(UTC)
            session.add(connection)
            session.commit()

    @classmethod
    def _record_start(
        cls, user_id: uuid.UUID, server: str, start: OAuthStart
    ) -> tuple[uuid.UUID, dict[str, Any]]:
        """The user's credential for the server, made now if this is the first
        sign-in. Nothing of ``start`` is written to it: the callback does that,
        so an abandoned start can't break a sign-in that works. Commits."""
        url = start.endpoint_url
        with core_db.create_session() as session:
            # The credential first, as deleting one locks them.
            _credential(session, cls._connection(session, user_id, url), lock=True)
            connection = cls._locked_connection(session, user_id, url)
            credential = _credential(session, connection, lock=True)
            data: dict[str, Any] = {
                "label": server,
                **sign_in_data(credential),
                "endpoint_url": url,
                "transport": "streamable-http",
                "auth_mode": "oauth_dcr",
            }
            if credential is None:
                credential = Credential(
                    name=f"{server} (plugin sign-in)",
                    type=CredentialType.MCP_PROVIDER,
                    notes=(
                        f"Your sign-in to {url}, for the plugins that use it. "
                        "Deleting it signs you out."
                    ),
                    mcp_auth_mode="oauth_dcr",
                    owner_id=user_id,
                )
            credential.encrypted_data = security.encrypt_field(json.dumps(data))
            session.add(credential)
            session.flush()
            connection.credential_id = credential.id
            connection.probe = "oauth"
            connection.error = None
            connection.updated_at = datetime.now(UTC)
            session.add(connection)
            credential_id = credential.id
            session.commit()
            return credential_id, data

    @classmethod
    async def sign_out(cls, session: Session, user_id: uuid.UUID, url: str) -> None:
        """Delete the user's sign-in to ``url``, if any."""
        from app.services.credentials.credentials_service import CredentialsService

        connection = cls._connection(session, user_id, url)
        if connection is None:
            return
        credential_id = connection.credential_id
        connection.error = None
        session.add(connection)
        session.commit()
        if credential_id is None:
            return
        try:
            await CredentialsService.delete_credential(
                session, credential_id, owner_id=user_id, force=True
            )
        except ValueError:
            return  # Deleted meanwhile.
        _sync_agents_later(user_id, url)

    @staticmethod
    def on_signed_in(session: Session, credential: Credential) -> None:
        """A sign-in was finished; nothing to do unless a plugin's server asked."""
        connection = session.exec(
            select(PluginMcpConnection).where(
                PluginMcpConnection.credential_id == credential.id
            )
        ).first()
        if connection is None:
            return
        user_id, url = connection.user_id, connection.server_url
        connection.error = None
        session.add(connection)
        session.commit()
        _sync_agents_later(user_id, url)


def _credential(
    session: Session, connection: PluginMcpConnection | None, *, lock: bool = False
) -> Credential | None:
    if connection is None or connection.credential_id is None:
        return None
    query = (
        select(Credential)
        .where(
            Credential.id == connection.credential_id,
            Credential.owner_id == connection.user_id,
        )
        .execution_options(populate_existing=True)
    )
    return session.exec(query.with_for_update() if lock else query).first()


# ── The agents' environments ────────────────────────────────────────────────


def agents_using(session: Session, user_id: uuid.UUID, url: str) -> list[uuid.UUID]:
    """The user's agents with a switched-on plugin that needs exactly ``url``."""
    agent_ids = session.exec(
        select(AgentPluginLink.agent_id)
        .join(Agent, col(Agent.id) == AgentPluginLink.agent_id)
        .where(Agent.owner_id == user_id)
        .distinct()
    ).all()
    return [
        agent_id
        for agent_id in agent_ids
        if any(
            need.url == url and _may_be_managed(need)
            for link in enabled_links(session, agent_id)
            for need in link_servers(link)
        )
    ]


def _sync_agents_later(user_id: uuid.UUID, url: str) -> None:
    if mcp_enabled():
        create_task_with_error_logging(
            _sync_agents(user_id, url), task_name="plugin_mcp_sync"
        )


async def _sync_agents(user_id: uuid.UUID, url: str) -> None:
    from app.services.plugins.llm_plugin_service import LLMPluginService

    with core_db.create_session() as session:
        agent_ids = agents_using(session, user_id, url)
    for agent_id in agent_ids:
        try:
            with core_db.create_session() as session:
                # Running ones only: waking a sleeping one syncs it anyway, and
                # signing in is no reason to start an environment.
                await LLMPluginService.sync_plugins_to_agent_environments(
                    session=session,
                    agent_id=agent_id,
                    user_id=user_id,
                    running_only=True,
                )
        except Exception as exc:
            logger.error(
                "Plugins of agent %s not synced: %s", agent_id, type(exc).__name__
            )
