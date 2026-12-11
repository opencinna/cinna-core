"""The GitHub token an agent's ``gh`` and ``git`` run with: its owner's.

The token reaches everything the owner's installations reach, and cannot be
narrowed. So what is checked here limits *when* it is handed out: only while the
owner runs the agent (``run_gate``), and only for a repository one of its plugins
needs and the owner confirmed. The refusals are sentences for a person: the
``gh`` wrapper in the container prints them as they are.
"""
import asyncio
import logging
import uuid
from dataclasses import dataclass
from typing import Literal

from sqlmodel import Session

from app.core import db as core_db
from app.models import Agent
from app.services.agents import run_gate
from app.services.github import github_api
from app.services.github.coverage_service import (
    UNCOVERED_REFRESH_AFTER,
    GitHubCoverageService,
    RepositoryState,
    load_account,
    repository_state,
)
from app.services.github.errors import (
    GitHubError,
    GitHubReconnectNeeded,
    GitHubSignInNeeded,
)
from app.services.github.token_service import GitHubAccess, GitHubTokenService
from app.services.plugins.plugin_repositories import github_enabled, repository_grant

logger = logging.getLogger(__name__)

TokenOp = Literal["read", "write"]

# Shorter than the wrapper waits (25 s), so it always hears the answer.
ANSWER_WITHIN_SECONDS = 20.0

_FINISH_SETUP = (
    "Ask the user to finish setup by the message box, then run this command again."
)


@dataclass(frozen=True)
class AgentRun:
    """Who asks, as plain values: no database object outlives the connection."""

    agent_id: uuid.UUID
    owner_id: uuid.UUID
    environment_id: uuid.UUID


class AgentTokenRefusal(Exception):
    """No token. ``message`` is for a person and names only a validated ``repo``."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        owner: str | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.owner = owner
        self.retry_after = retry_after


_GATE_MESSAGES = {
    run_gate.RunRefusal.SOMEONE_ELSE: (
        "Someone other than the owner has used this agent, so Cinna doesn't give it "
        "GitHub access. The owner can allow it again in the agent's Addons tab."
    ),
    run_gate.RunRefusal.NO_OWNER_RUN: (
        "Cinna gives this agent GitHub access only while its owner is running it. "
        "Ask the owner to say continue in a chat."
    ),
}


class AgentGitHubTokenService:
    @classmethod
    async def get_token(
        cls, run: AgentRun, repo: str | None, op: TokenOp
    ) -> GitHubAccess:
        """The owner's token for one repository.

        May call GitHub: the caller holds no database connection.

        Raises:
            AgentTokenRefusal
        """
        outcome = "error"
        try:
            access = await cls._decide(run, repo, op)
            outcome = "given"
            return access
        except AgentTokenRefusal as exc:
            outcome = exc.code
            raise
        finally:
            logger.info(
                "github token: agent=%s env=%s repo=%s op=%s outcome=%s",
                run.agent_id,
                run.environment_id,
                repo if repo and _is_repository(repo) else "-",
                op,
                outcome,
            )

    @classmethod
    async def _decide(
        cls, run: AgentRun, repo: str | None, op: TokenOp
    ) -> GitHubAccess:
        with core_db.create_session() as session:
            _require_open(session, run.agent_id)
            full_name = _named(repo)
            _require_declared(session, run.agent_id, full_name, op)
        try:
            async with asyncio.timeout(ANSWER_WITHIN_SECONDS):
                access = await cls._owners_token(run.owner_id, full_name, op)
        except GitHubSignInNeeded:
            raise _sign_in() from None
        except GitHubReconnectNeeded:
            raise _reconnect() from None
        except (GitHubError, TimeoutError):
            if not github_enabled():
                raise _off() from None
            raise _unreachable() from None
        # Somebody else may have started while GitHub was asked.
        with core_db.create_session() as session:
            _require_open(session, run.agent_id)
            _require_declared(session, run.agent_id, full_name, op)
        return access

    @classmethod
    async def _owners_token(
        cls, owner_id: uuid.UUID, full_name: str, op: TokenOp
    ) -> GitHubAccess:
        url = f"{github_api.web_url()}/{full_name}"
        state = _state(owner_id, url, op)
        if state in ("needs_access", "unknown"):
            await GitHubCoverageService.refresh_quietly(
                owner_id,
                read_urls=[url] if op == "read" else [],
                max_age=UNCOVERED_REFRESH_AFTER,
            )
            state = _state(owner_id, url, op)
        if state == "needs_sign_in":
            raise _sign_in()
        if state == "needs_reconnect":
            raise _reconnect()
        if state == "needs_access":
            raise AgentTokenRefusal(
                409,
                "install",
                f"Cinna's GitHub app can't reach {full_name} yet. {_FINISH_SETUP}",
                owner=full_name.partition("/")[0],
            )
        # Covered, or not known: then GitHub itself decides.
        return await GitHubTokenService.get_access(owner_id)


def _state(owner_id: uuid.UUID, url: str, op: TokenOp) -> RepositoryState:
    with core_db.create_session() as session:
        return repository_state(load_account(session, owner_id), url, op).state


def _require_open(session: Session, agent_id: uuid.UUID) -> None:
    if not github_enabled():
        raise _off()
    agent = session.get(Agent, agent_id)
    refusal = (
        run_gate.refusal(session, agent) if agent else run_gate.RunRefusal.NO_OWNER_RUN
    )
    if refusal is not None:
        raise AgentTokenRefusal(403, "unavailable", _GATE_MESSAGES[refusal])


def _is_repository(repo: str) -> bool:
    owner, _, name = repo.partition("/")
    return github_api.is_repository_name(owner, name)


def _named(repo: str | None) -> str:
    if repo is None:
        raise AgentTokenRefusal(
            403,
            "not_declared",
            "Cinna gives GitHub access one repository at a time. "
            "Name it with -R owner/repo.",
        )
    if not _is_repository(repo):
        raise AgentTokenRefusal(
            422, "invalid_request", "Cinna could not read that repository name."
        )
    return repo


def _require_declared(
    session: Session, agent_id: uuid.UUID, full_name: str, op: TokenOp
) -> None:
    grant = repository_grant(session, agent_id, full_name)
    if grant.declared is None:
        message = (
            f"No plugin of this agent needs {full_name}, so Cinna doesn't give it "
            f"access. If it's public, read it with: "
            f"git clone https://github.com/{full_name}"
        )
    elif op == "write" and grant.declared == "read":
        message = f"The plugin needs {full_name} for reading only."
    elif grant.confirmed is None or (op == "write" and grant.confirmed == "read"):
        message = (
            f"The owner hasn't confirmed {full_name} for this agent yet. {_FINISH_SETUP}"
        )
    else:
        return
    raise AgentTokenRefusal(403, "not_declared", message)


def _off() -> AgentTokenRefusal:
    return AgentTokenRefusal(
        403, "unavailable", "GitHub isn't available on this Cinna."
    )


def _sign_in() -> AgentTokenRefusal:
    return AgentTokenRefusal(
        409, "sign_in", f"GitHub isn't connected. {_FINISH_SETUP}"
    )


def _reconnect() -> AgentTokenRefusal:
    return AgentTokenRefusal(
        409, "reconnect", f"The GitHub sign-in has expired. {_FINISH_SETUP}"
    )


def _unreachable() -> AgentTokenRefusal:
    return AgentTokenRefusal(
        503,
        "unavailable",
        "GitHub could not be reached. Try again in a moment.",
        retry_after=5,
    )
