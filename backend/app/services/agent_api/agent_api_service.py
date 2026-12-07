"""
Agent REST API Service — business logic for the producer side of the
``agent_api`` (cinna_api) feature.

A producer agent writes plain decorated Python functions under
``/app/workspace/agent_api/`` and the platform supervises a real FastAPI app
inside its container. This service resolves the producer agent + its running
environment, serves the harvested OpenAPI spec (from cache or a short-lived
import-only harvest — *never* by spawning the serving child), keeps the env
alive for API traffic, auto-activates a suspended producer env, and loads the
declarative ``policy.yaml`` guardrails (fail-closed on parse error).

It also enforces the producer's policy at the proxy edge before a consumer
request reaches the producer's app (``enforce_policy``): method / body / rate /
path guardrails, plus optional per-user scope gating declared in
``policy.yaml`` (the producer remains the primary authorizer).

The environment-resolution rule is inherited verbatim from
``WebappService.resolve_agent_environment()`` so the resolved env is stable
across blue-green swap / rebuild, exactly like the webapp.
"""
import asyncio
import logging
import time
import uuid
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import yaml
from sqlmodel import Session

from app.core.db import create_session
from app.models import Agent, AgentApiTokenKind, AgentEnvironment, User

if TYPE_CHECKING:
    from app.models import AgentApiToken
from app.services.environments.environment_service import EnvironmentService
from app.services.webapp.webapp_service import (
    WebappService,
    WebappError,
    WebappNotFoundError,
    WebappPermissionError,
    WebappNotAvailableError,
)

logger = logging.getLogger(__name__)

# Request-loop protection (plan §4.5). An agent_api call can hit a producer
# whose handler calls another agent_api (A→B→A). Timeouts compose additively and
# each hop pins a proxy connection open, so we propagate a shrinking deadline and
# cap nesting depth. These are passed as request headers between hops.
DEADLINE_HEADER = "x-cinna-agent-api-deadline-ms"   # remaining budget, ms
HOP_DEPTH_HEADER = "x-cinna-agent-api-hop-depth"     # nested-call counter
MAX_HOP_DEPTH = 4                                     # reject beyond N nested calls
DEFAULT_DEADLINE_MS = 60_000                          # 60 s top-level budget
HOP_DEADLINE_SHRINK_MS = 1_000                        # subtract per hop

# Cold-start grace window. When a consumer hits a suspended/stopped producer
# env, we kick off activation and block the request for up to this long waiting
# for the container to come up, then forward the call — so the first call after
# an idle period just takes a little longer instead of failing. Container starts
# are usually fast; if activation fails or exceeds the budget we return a proper
# 503 (the consumer retries, by which point the env is typically already up).
ACTIVATION_WAIT_SECONDS = 10.0
ACTIVATION_POLL_INTERVAL = 0.5                        # status re-check cadence

# How often a response that is still streaming rechecks its caller and bumps
# ``last_activity_at``. Must stay well below the shortest suspension threshold
# (10 minutes).
STREAM_ACTIVITY_INTERVAL_SECONDS = 60.0

# Env statuses that a consumer request can wake on its own — a suspended or
# stopped producer env is auto-activated; any other non-running status
# (creating / error / unknown) is not something we kick off here.
WAKEABLE_ENV_STATUSES = ("suspended", "stopped")

# In-process sliding-window rate-limit state: token_id -> list[monotonic ts].
# A backstop, not the primary defence (the deadline + hop-depth limit are). This
# is per-process; a multi-worker deployment gets per-worker windows, so the
# effective limit is N_workers × the policy's rate_limit. Acceptable for a
# backstop; a shared store is out of scope.
_rate_limit_hits: dict[uuid.UUID, list[float]] = {}
# The dict is keyed by token id and would otherwise grow forever — every token
# that ever called leaves an entry behind, and external keys widen that
# key-space (plan D11). Sweep entries whose newest hit is older than the widest
# window we could still be counting, at most once per interval.
_RATE_LIMIT_PRUNE_INTERVAL = 300.0   # seconds between sweeps
_RATE_LIMIT_ENTRY_TTL = 3600.0       # drop buckets idle for longer than this
_rate_limit_last_prune: float = 0.0

# Path of the declarative guardrails file inside the producer workspace.
POLICY_FILE_PATH = "agent_api/policy.yaml"
# Hard cap on the policy file we will read into memory.
MAX_POLICY_BYTES = 64 * 1024

# Policy defaults (see plan §4.2). These are also the fail-closed values used
# when the file is missing or cannot be parsed.
DEFAULT_POLICY: dict = {
    "read_only": True,
    "auth": "required",
    "max_body_bytes": 10 * 1024 * 1024,  # 10 MB
    "rate_limit": "60/min",
    "expose_spec": True,
    "allowed_paths": ["*"],
    # Per-user scope catalog (D6). Canonical form: list of
    # {name, description, requires:[{method, path}]}. Empty = no scopes declared.
    "scopes": [],
}
# Policy used when parsing fails — deny everything (fail closed). A parse error
# means we cannot trust the producer's stated guardrails, so we lock the API
# down rather than open it up.
FAIL_CLOSED_POLICY: dict = {
    "read_only": True,
    "allowed_methods": [],  # deny every verb
    "auth": "required",
    "max_body_bytes": 0,
    "rate_limit": "0/min",
    "expose_spec": False,
    "allowed_paths": [],
    "scopes": [],
    "error": "policy.yaml could not be parsed — failing closed (deny-all)",
}


class AgentApiStreamRevokedError(Exception):
    """Raised inside a response stream whose caller lost access.

    It is raised after the response has started, so the server aborts the
    connection and the client sees an incomplete body, not a finished one.
    """


class AgentApiError(Exception):
    """Base exception for agent REST API service errors."""

    def __init__(
        self, message: str, status_code: int = 400, code: str | None = None
    ):
        self.message = message
        self.status_code = status_code
        # Machine-readable reason for coded callers (account CLI); web routes
        # keep answering the plain message.
        self.code = code
        super().__init__(message)


class AgentApiNotFoundError(AgentApiError):
    """Agent (or its environment) does not exist / is not accessible."""

    def __init__(self, message: str = "Agent not found"):
        super().__init__(message, status_code=404, code="agent_not_found")


class AgentApiDisabledError(AgentApiError):
    """The agent REST API feature is disabled for this agent."""

    def __init__(self, message: str = "Agent REST API is disabled for this agent"):
        super().__init__(message, status_code=400)


class AgentApiNotRunningError(AgentApiError):
    """The producer environment is not running (booting / suspended)."""

    def __init__(self, message: str = "Producer environment is not running"):
        super().__init__(message, status_code=503)


class AgentApiAuthError(AgentApiError):
    """Token missing / invalid / revoked / expired."""

    def __init__(self, message: str = "Invalid or expired token"):
        super().__init__(message, status_code=401)


class AgentApiPolicyError(AgentApiError):
    """A request violates the producer's policy.yaml at the proxy edge.

    Carries the specific status (405 / 413 / 429 / 403) and an optional
    ``retry_after`` for rate-limit responses.
    """

    def __init__(self, message: str, status_code: int, retry_after: int | None = None):
        self.retry_after = retry_after
        super().__init__(message, status_code=status_code)


class AgentApiService:
    """Service for the producer side of the agent REST API."""

    # ------------------------------------------------------------------ #
    # Environment resolution                                              #
    # ------------------------------------------------------------------ #

    @staticmethod
    def resolve_producer_environment(
        session: Session,
        agent_id: uuid.UUID,
        user_id: uuid.UUID,
        is_superuser: bool = False,
        require_agent_api_enabled: bool = True,
    ) -> tuple[Agent, AgentEnvironment]:
        """
        Resolve the producer agent + its active running environment.

        Delegates the env-selection rule verbatim to
        ``WebappService.resolve_agent_environment()`` (do not invent a new one —
        this guarantees the resolved env is the same one the webapp would pick
        and is stable across blue-green swap / rebuild), then re-checks the
        ``agent_api_enabled`` toggle and re-maps the webapp domain exceptions to
        the agent-api exception hierarchy.

        Raises:
            AgentApiNotFoundError: Agent not found or not owned by the user.
            AgentApiDisabledError: ``agent_api_enabled`` is false.
            AgentApiNotRunningError: No active env, or env not running.
        """
        try:
            # We resolve with webapp-enabled check disabled — the agent_api
            # toggle is independent of webapp_enabled — and apply the agent_api
            # gate ourselves below.
            agent, environment = WebappService.resolve_agent_environment(
                session,
                agent_id,
                user_id,
                is_superuser=is_superuser,
                require_webapp_enabled=False,
            )
        except (WebappNotFoundError, WebappPermissionError) as e:
            # 404 for both not-found and permission-denied to avoid leaking
            # existence (matches the webapp/A2A convention).
            raise AgentApiNotFoundError("Agent not found") from e
        except WebappNotAvailableError as e:
            # "No active environment" surfaces here from the webapp service.
            raise AgentApiNotRunningError(str(e)) from e
        except WebappError as e:
            # Env not running / not found.
            raise AgentApiNotRunningError(e.message) from e

        if require_agent_api_enabled and not agent.agent_api_enabled:
            raise AgentApiDisabledError("Agent REST API is disabled for this agent")

        return agent, environment

    @staticmethod
    def resolve_agent_only(
        session: Session,
        agent_id: uuid.UUID,
        user_id: uuid.UUID,
        is_superuser: bool = False,
    ) -> Agent:
        """
        Resolve + ownership-check the agent WITHOUT requiring a running env.

        Used by ``_status``, which must report ``disabled`` / ``not_running``
        without raising on a suspended or absent environment.
        """
        agent = session.get(Agent, agent_id)
        if not agent:
            raise AgentApiNotFoundError("Agent not found")
        if agent.owner_id != user_id and not is_superuser:
            # 404, not 403, to avoid leaking existence.
            raise AgentApiNotFoundError("Agent not found")
        return agent

    # ------------------------------------------------------------------ #
    # Keep-alive / activation                                             #
    # ------------------------------------------------------------------ #

    @staticmethod
    def update_last_activity(session: Session, environment: AgentEnvironment) -> None:
        """Bump ``last_activity_at`` so the suspension scheduler respects API traffic."""
        environment.last_activity_at = datetime.now(UTC)
        session.add(environment)
        session.commit()

    @staticmethod
    async def keep_alive_while_streaming(
        environment_id: uuid.UUID,
        stream: AsyncGenerator[bytes],
        still_allowed: Callable[[Session], bool],
    ) -> AsyncGenerator[bytes]:
        """
        Pass ``stream`` on unchanged, counting its data as environment activity.

        The caller has already authorized and bumped for the request itself, so
        only a chunk that arrives an interval or more later does so again. Once
        ``still_allowed`` says no, the stream is aborted at the next chunk by
        raising ``AgentApiStreamRevokedError``, so the client cannot mistake the
        cut body for a complete one.

        The check and the bump run in a worker thread and are never awaited: a
        slow database must not hold back live events. Closing this generator
        closes ``stream``.
        """
        loop = asyncio.get_running_loop()
        last_tick = time.monotonic()
        tick: asyncio.Future[bool] | None = None
        async with aclosing(stream):
            async for chunk in stream:
                if tick is not None and tick.done():
                    if not tick.result():
                        logger.info(
                            "agent_api: stream of environment %s ended because "
                            "access was revoked",
                            environment_id,
                        )
                        raise AgentApiStreamRevokedError(str(environment_id))
                    tick = None
                now = time.monotonic()
                if tick is None and now - last_tick >= STREAM_ACTIVITY_INTERVAL_SECONDS:
                    last_tick = now
                    tick = loop.run_in_executor(
                        None, AgentApiService._stream_tick, environment_id, still_allowed
                    )
                yield chunk

    @staticmethod
    def _stream_tick(
        environment_id: uuid.UUID, still_allowed: Callable[[Session], bool]
    ) -> bool:
        """
        Recheck the caller and bump activity, in a short-lived session of its own.

        Returns False only when the caller was refused. Never raises: an error
        (database down) is logged and leaves the stream running.
        """
        try:
            with create_session() as session:
                if not still_allowed(session):
                    return False
                environment = session.get(AgentEnvironment, environment_id)
                if environment is not None:
                    AgentApiService.update_last_activity(session, environment)
        except Exception:
            logger.warning(
                "Could not recheck and bump streaming environment %s",
                environment_id,
                exc_info=True,
            )
        return True

    @staticmethod
    def owner_still_allowed(session: Session, agent_id: uuid.UUID, user: User) -> bool:
        """Whether ``user`` may still use the owner proxy of the agent's API."""
        try:
            agent = AgentApiService.resolve_agent_only(
                session, agent_id, user.id, is_superuser=user.is_superuser
            )
        except AgentApiNotFoundError:
            return False
        return agent.agent_api_enabled

    @staticmethod
    def consumer_still_allowed(
        session: Session,
        *,
        agent_id: uuid.UUID,
        token_value: str,
        caller_user_id: uuid.UUID | None,
        method: str,
        path: str,
    ) -> bool:
        """
        Whether a consumer request that was authorized earlier still would be.

        Covers the API toggle, the presented key and the scopes the endpoint is
        gated by. ``caller_user_id`` is the identity resolved at the start: its
        short-lived identity token may have expired since. Records no use and
        does not count against the rate limit. Raises when a lookup fails.
        """
        from app.services.agent_api.agent_api_grant_service import AgentApiGrantService
        from app.services.agent_api.agent_api_token_service import AgentApiTokenService

        agent = session.get(Agent, agent_id)
        if agent is None or not agent.agent_api_enabled:
            return False
        token = AgentApiTokenService.find_valid_token(
            session,
            agent_id,
            token_value,
            external_access_enabled=agent.agent_api_external_access_enabled,
        )
        if token is None:
            return False
        scopes = AgentApiGrantService.effective_scopes_for_call(
            session, agent, token, caller_user_id, raise_on_error=True
        )
        try:
            AgentApiService._enforce_scopes(
                AgentApiService.get_effective_policy(session, agent),
                method,
                path,
                scopes,
                AgentApiService.resolve_identity_enabled(agent, token),
            )
        except AgentApiPolicyError:
            return False
        return True

    @staticmethod
    async def auto_activate_if_wakeable(
        session: Session,
        agent: Agent,
        environment: AgentEnvironment | None,
    ) -> dict:
        """
        Return a readiness status dict for the producer env, auto-activating it
        when suspended or stopped. Reuses ``EnvironmentService.activate_environment``
        (which internally starts the container, handling both the suspended and
        stopped cases) so consumers get the same ``activating`` → ``running``
        semantics as a chat message.

        Returns a dict with ``status`` (running | activating | error) and a
        human-readable ``message``.
        """
        if not environment:
            return {"status": "error", "message": "No active environment"}

        if environment.status == "running":
            return {"status": "running", "message": "Producer environment is running"}

        if environment.status in ("creating", "starting", "activating"):
            return {"status": "activating", "message": "Producer environment is starting"}

        if environment.status in WAKEABLE_ENV_STATUSES:
            from app.services.environments.env_audit import env_action_default
            from app.services.environments.env_audit.catalog import (
                ACTOR_AGENT,
                TRIGGER_AGENT_API_WAKE,
            )

            try:
                with env_action_default(
                    actor_type=ACTOR_AGENT, trigger=TRIGGER_AGENT_API_WAKE
                ):
                    await EnvironmentService.activate_environment(
                        session, agent.id, environment.id
                    )
                return {"status": "activating", "message": "Producer environment is waking up"}
            except Exception as e:
                logger.error(
                    "agent_api auto-activation failed for env %s: %s",
                    environment.id, e,
                )
                return {"status": "error", "message": str(e)}

        return {"status": "error", "message": f"Environment status: {environment.status}"}

    @staticmethod
    async def resolve_running_producer_env(
        session: Session,
        agent: Agent,
    ) -> AgentEnvironment:
        """
        Resolve + auto-activate the producer's env on the PRODUCER's behalf.

        The token's owner is the producer, so we resolve as that owner and the
        webapp env-selection rule applies unchanged.

        - **Fast path:** the env is already running → return it immediately.
        - **Cold path:** the env is suspended / stopped / mid-activation → kick
          off activation and block up to ``ACTIVATION_WAIT_SECONDS`` for it to
          come up, then return the now-running env so the caller can forward the
          request. The consumer's first call after an idle period just takes a
          little longer; subsequent calls hit the fast path.

        Raises ``AgentApiNotRunningError`` (503) only when activation errors out
        or the env is still not running after the grace window — the consumer
        retries, by which point the env is typically already up.
        """
        try:
            _agent, environment = AgentApiService.resolve_producer_environment(
                session,
                agent.id,
                agent.owner_id,
                is_superuser=False,
                require_agent_api_enabled=True,
            )
            return environment
        except AgentApiNotRunningError:
            pass

        environment = None
        if agent.active_environment_id:
            environment = session.get(AgentEnvironment, agent.active_environment_id)
        if environment is None:
            raise AgentApiNotRunningError("No active environment")

        # Kick off activation (handles suspended / stopped / already in-progress).
        status = await AgentApiService.auto_activate_if_wakeable(
            session, agent, environment
        )
        if status["status"] == "running":
            return environment
        if status["status"] == "error":
            raise AgentApiNotRunningError(
                status.get("message", "Producer environment is not running")
            )

        # status == "activating" → block briefly for the container to come up.
        return await AgentApiService._wait_for_running_env(session, environment.id)

    @staticmethod
    async def _wait_for_running_env(
        session: Session,
        environment_id: uuid.UUID,
    ) -> AgentEnvironment:
        """
        Block until the env reaches ``running`` (up to ``ACTIVATION_WAIT_SECONDS``).

        Each poll reads the status through a short-lived ``create_session()`` —
        a fresh session per iteration — for two reasons: (1) it does not pin the
        request's pooled connection across the ``asyncio.sleep`` (the connection
        is released before each wait, so concurrent cold starts can't starve the
        pool), and (2) background activation commits its status transitions in
        its own session, which a fresh read observes. This mirrors
        ``SessionService._wait_for_environment_ready``. The status is checked
        once before the first sleep, so an already-ready env returns without a
        polling delay. On success the now-running env is re-read into the
        caller's ``session`` (and ``refresh``ed) so ``update_last_activity`` and
        the adapter lookup operate on a bound, fresh instance.

        Raises ``AgentApiNotRunningError`` (503) if activation fails (env →
        ``error``) or the grace window elapses before the env is running — the
        consumer retries, by which point the env is typically up.
        """
        import asyncio
        import time

        deadline = time.monotonic() + ACTIVATION_WAIT_SECONDS
        while True:
            with create_session() as poll_db:
                env = poll_db.get(AgentEnvironment, environment_id)
                if env is None:
                    raise AgentApiNotRunningError("Producer environment no longer exists")
                status = env.status
                status_message = env.status_message

            if status == "running":
                break
            if status == "error":
                raise AgentApiNotRunningError(
                    status_message or "Producer environment failed to start"
                )
            if time.monotonic() >= deadline:
                raise AgentApiNotRunningError(
                    "Producer environment is still starting; retry shortly"
                )
            await asyncio.sleep(ACTIVATION_POLL_INTERVAL)

        # Re-bind the running env to the request session for the caller.
        env = session.get(AgentEnvironment, environment_id)
        if env is None:
            raise AgentApiNotRunningError("Producer environment no longer exists")
        session.refresh(env)
        return env

    @staticmethod
    async def authorize_consumer_request(
        session: Session,
        agent: Agent,
        token: "AgentApiToken",
        method: str,
        path: str,
        body_size: int,
        incoming_headers: dict,
        caller_scopes: list[str] | None = None,
    ) -> tuple[AgentEnvironment, dict]:
        """
        Authorize a token-authenticated consumer request end-to-end.

        Orchestrates: load the cached policy (fail-closed; defaults when cold) →
        enforce it (method / body / rate / path / hop-depth / scopes) → compute
        the propagated deadline + hop-depth headers → resolve + auto-activate the
        producer env. Enforcement runs BEFORE env resolution so a 405/413/429/403
        never wakes a suspended env.

        ``caller_scopes`` is the per-user grant resolved by the proxy (Phase 2);
        combined with ``resolve_identity_enabled`` it drives the OPTIONAL edge
        scope enforcement (D8). It is resolved by the caller (the proxy) so
        identity resolution stays at the proxy chokepoint.

        Returns ``(environment, hop_headers)`` where ``hop_headers`` must be
        injected into the downstream proxy request.

        Raises ``AgentApiPolicyError`` (405/413/429/403) or
        ``AgentApiNotRunningError`` (503).
        """
        policy = AgentApiService.get_effective_policy(session, agent)

        AgentApiService.enforce_policy(
            policy,
            method=method,
            path=path,
            body_size=body_size,
            token=token,
            hop_depth=AgentApiService.incoming_hop_depth(incoming_headers),
            caller_scopes=caller_scopes,
            identity_enabled=AgentApiService.resolve_identity_enabled(agent, token),
        )

        hop_headers = AgentApiService.next_hop_headers(incoming_headers)
        environment = await AgentApiService.resolve_running_producer_env(session, agent)
        return environment, hop_headers

    @staticmethod
    def resolve_identity_enabled(agent: Agent, token: "AgentApiToken | None") -> bool:
        """Whether per-user scopes apply to this call (plan D3).

        ``agent_api_identity_enabled`` means "attribute and scope my *anonymous
        connection* callers" — an opt-in, because a connection's identity is
        inferred from a token the platform injects.

        An **external key** carries its identity deliberately: the issuer picked
        the subject user at mint time. Gating it behind the same flag would let
        an owner assign scopes to a key and have them silently not injected — a
        dead-scope state that looks configured but does nothing. So an external
        key enables identity on its own.

        Both scope INJECTION (at the proxy) and the optional edge ENFORCEMENT
        (``enforce_policy``) read this one expression.
        """
        if bool(agent.agent_api_identity_enabled):
            return True
        return token is not None and token.kind == AgentApiTokenKind.EXTERNAL.value

    @staticmethod
    def get_effective_policy(session: Session, agent: Agent) -> dict:
        """
        Return the policy to enforce for a consumer request, from the env cache.

        Falls back to ``DEFAULT_POLICY`` (read_only=true) when no policy has been
        cached yet. A fail-closed (deny-all) policy is honored as-is.
        """
        environment: AgentEnvironment | None = None
        if agent.active_environment_id:
            environment = session.get(AgentEnvironment, agent.active_environment_id)
        if environment and environment.agent_api_policy_cache:
            return environment.agent_api_policy_cache
        return dict(DEFAULT_POLICY)

    # ------------------------------------------------------------------ #
    # Status                                                              #
    # ------------------------------------------------------------------ #

    @staticmethod
    async def get_status(
        session: Session,
        agent: Agent,
        environment: AgentEnvironment | None,
    ) -> dict:
        """
        Build/run status for the producer API (owner preview).

        Reports ``state`` of ``disabled`` | ``not_running`` | ``running`` |
        ``error``, whether the spec is available, the last boot error, and a
        cached policy summary. Does NOT require ``agent_api_enabled`` (so the UI
        can render the enable CTA) and never spawns the serving child.
        """
        base: dict = {
            "agent_api_enabled": agent.agent_api_enabled,
            "spec_available": False,
            "last_error": None,
            "policy": None,
            # Spec freshness is tracked separately from serving-child health so a
            # stale cached spec is visible instead of masquerading as current:
            # the live ``state`` reflects the serving child, while
            # ``spec_fetched_at`` dates the last successful harvest.
            "spec_fetched_at": None,
        }

        if not agent.agent_api_enabled:
            return {**base, "state": "disabled"}

        # Surface cached values even when the env is not running.
        if environment is not None:
            base["spec_available"] = environment.agent_api_spec_parsed is not None
            base["last_error"] = environment.agent_api_spec_error
            base["policy"] = environment.agent_api_policy_cache
            if environment.agent_api_spec_fetched_at is not None:
                base["spec_fetched_at"] = environment.agent_api_spec_fetched_at.isoformat()

        if not environment or environment.status != "running":
            status_label = environment.status if environment else "no_environment"
            return {**base, "state": "not_running", "env_status": status_label}

        # Env is running — ask env-core for live status (no child spawn).
        try:
            lifecycle = EnvironmentService.get_lifecycle_manager()
            adapter = lifecycle.get_adapter(environment)
            live = await adapter.get_agent_api_status()
        except Exception as e:
            logger.debug("agent_api get_status adapter error for env %s: %s", environment.id, e)
            return {**base, "state": "error", "last_error": str(e)}

        live_state = live.get("state", "running")
        return {
            **base,
            "state": live_state,
            "spec_available": live.get("spec_available", base["spec_available"]),
            "last_error": live.get("last_error") or base["last_error"],
            "policy": live.get("policy") or base["policy"],
            "child_running": live.get("child_running", False),
            "has_app": live.get("has_app", False),
        }

    # ------------------------------------------------------------------ #
    # Spec (cache + import-only harvest; never spawns the serving child)  #
    # ------------------------------------------------------------------ #

    @staticmethod
    async def get_spec(
        session: Session,
        environment: AgentEnvironment,
        *,
        force_refresh: bool = False,
    ) -> dict:
        """
        Return the harvested OpenAPI spec.

        Serves from the ``agent_api_spec_parsed`` cache on the env row when
        present and not forced. Otherwise performs a short-lived import-only
        harvest via env-core (``GET /agent-api/openapi.json``) — which imports
        the modules and calls ``app.openapi()`` *without* spawning the serving
        child — and caches the result.

        Raises:
            AgentApiNotRunningError: env not running and no cached spec.
            AgentApiError: harvest failed.
        """
        if not force_refresh and environment.agent_api_spec_parsed is not None:
            return environment.agent_api_spec_parsed

        if environment.status != "running":
            # Can't harvest from a stopped env, and the cache is cold.
            raise AgentApiNotRunningError(
                f"Producer environment must be running to harvest the spec "
                f"(current: {environment.status})"
            )

        lifecycle = EnvironmentService.get_lifecycle_manager()
        adapter = lifecycle.get_adapter(environment)
        try:
            spec = await adapter.get_agent_api_spec()
        except Exception as e:
            logger.warning(
                "agent_api spec harvest failed for env %s: %s", environment.id, e
            )
            AgentApiService._persist_spec_error(environment, str(e), session)
            raise AgentApiError(f"Failed to harvest agent API spec: {e}", status_code=502) from e

        AgentApiService.cache_spec(session, environment, spec)
        return spec

    @staticmethod
    def cache_spec(
        session: Session,
        environment: AgentEnvironment,
        spec: dict,
    ) -> None:
        """Persist a freshly harvested spec onto the env row (clears prior error)."""
        env = session.get(AgentEnvironment, environment.id)
        if env is None:
            return
        env.agent_api_spec_parsed = spec
        env.agent_api_spec_fetched_at = datetime.now(UTC)
        env.agent_api_spec_error = None
        session.add(env)
        session.commit()
        session.refresh(env)

    @staticmethod
    def _persist_spec_error(
        environment: AgentEnvironment,
        error: str,
        session: Session,
    ) -> None:
        """Persist a harvest/boot error without clobbering a previously good spec."""
        try:
            env = session.get(AgentEnvironment, environment.id)
            if env is None:
                return
            env.agent_api_spec_error = error[:512]
            session.add(env)
            session.commit()
        except Exception as e:  # best-effort
            logger.debug("agent_api _persist_spec_error failed: %s", e)

    @staticmethod
    async def refresh_spec_cache(environment_id: uuid.UUID) -> None:
        """
        Re-harvest + re-cache the spec for an env, opening its own DB session.

        Called from the env-core reload notification handler so the owner sees a
        fresh spec (and any new boot error) without making a request. Best-effort
        — never raises.
        """
        from app.core.db import create_session

        agent_id: uuid.UUID | None = None
        state = "running"
        last_error: str | None = None
        try:
            with create_session() as session:
                env = session.get(AgentEnvironment, environment_id)
                if env is None or env.status != "running":
                    return
                agent_id = env.agent_id
                try:
                    await AgentApiService.get_spec(session, env, force_refresh=True)
                except AgentApiError as e:
                    # error already persisted by get_spec
                    state = "error"
                    last_error = e.message
                # Refresh the policy cache alongside the spec.
                await AgentApiService.load_policy(session, env, force_refresh=True)
                # Capture final error state for the event.
                session.refresh(env)
                if last_error is None and env.agent_api_spec_error:
                    state = "error"
                    last_error = env.agent_api_spec_error
        except Exception as e:
            logger.debug("agent_api refresh_spec_cache swallowed for env %s: %s", environment_id, e)
            return

        # Emit AGENT_API_STATUS_CHANGED so the owner UI updates live.
        if agent_id is not None:
            AgentApiService._fire_status_changed_event(
                agent_id, environment_id, state, last_error
            )

    @staticmethod
    async def handle_environment_activated(event_data: dict) -> None:
        """
        ``ENVIRONMENT_ACTIVATED`` handler: re-harvest the spec once the env is
        ``running``.

        env-core's own startup notify can arrive while the backend still shows
        the env as ``starting`` (workspace setup runs before the status flips),
        and ``refresh_spec_cache`` skips a non-running env — so edits synced
        while the env was down would otherwise stay stale until Refresh. Only
        for agents with ``agent_api_enabled``. Runs as a detached event-handler
        task (never delays the transition); best-effort, never raises.
        """
        try:
            meta = event_data.get("meta") or {}
            environment_id = meta.get("environment_id")
            if not environment_id:
                return
            env_id = uuid.UUID(str(environment_id))
            with create_session() as session:
                env = session.get(AgentEnvironment, env_id)
                agent = session.get(Agent, env.agent_id) if env else None
                if agent is None or not agent.agent_api_enabled:
                    return
        except Exception as e:
            logger.debug("agent_api activation refresh swallowed: %s", e)
            return
        await AgentApiService.refresh_spec_cache(env_id)

    @staticmethod
    def _fire_status_changed_event(
        agent_id: uuid.UUID,
        environment_id: uuid.UUID,
        state: str,
        last_error: str | None,
    ) -> None:
        """Emit AGENT_API_STATUS_CHANGED via the event bus (best-effort; never raises)."""
        try:
            import asyncio

            from app.core.db import create_session
            from app.models.agents.agent import Agent as AgentModel
            from app.models.events.event import EventType
            from app.services.events.event_service import event_service

            owner_id = None
            with create_session() as sess:
                agent = sess.get(AgentModel, agent_id)
                if agent:
                    owner_id = agent.owner_id
            if owner_id is None:
                return

            async def _emit() -> None:
                await event_service.emit_event(
                    event_type=EventType.AGENT_API_STATUS_CHANGED,
                    model_id=agent_id,
                    user_id=owner_id,
                    meta={
                        "agent_id": str(agent_id),
                        "environment_id": str(environment_id),
                        "state": state,
                        "last_error": last_error,
                    },
                )

            try:
                loop = asyncio.get_running_loop()
                loop.create_task(_emit())
            except RuntimeError:
                pass  # no running loop in a sync context
        except Exception as e:
            logger.debug("Failed to emit AGENT_API_STATUS_CHANGED: %s", e)

    # ------------------------------------------------------------------ #
    # Policy (fail-closed parse; cached on the env row)                   #
    # ------------------------------------------------------------------ #

    @staticmethod
    async def load_policy(
        session: Session,
        environment: AgentEnvironment,
        *,
        force_refresh: bool = False,
    ) -> dict:
        """
        Load + cache the producer's ``policy.yaml`` guardrails.

        Reads ``agent_api/policy.yaml`` from the producer workspace, parses it
        with ``yaml.safe_load`` merged over ``DEFAULT_POLICY``, and caches the
        result on ``agent_api_policy_cache``. Parse errors **fail closed**:
        the cached policy becomes ``FAIL_CLOSED_POLICY`` (deny-all) so a broken
        policy never widens access.

        A missing file is treated as "use the defaults" (not an error).

        Enforcement of the cached policy at the proxy edge is done by
        ``enforce_policy`` on the consumer route (Phase 2).
        """
        if not force_refresh and environment.agent_api_policy_cache is not None:
            return environment.agent_api_policy_cache

        if environment.status != "running":
            # Can't read the file; return cache or defaults without persisting.
            return environment.agent_api_policy_cache or dict(DEFAULT_POLICY)

        policy = await AgentApiService._fetch_and_parse_policy(environment)
        AgentApiService._cache_policy(session, environment, policy)
        return policy

    @staticmethod
    async def _fetch_and_parse_policy(environment: AgentEnvironment) -> dict:
        """Fetch ``policy.yaml`` via the adapter and parse it fail-closed."""
        lifecycle = EnvironmentService.get_lifecycle_manager()
        adapter = lifecycle.get_adapter(environment)
        try:
            meta, stream = await adapter.fetch_workspace_item_with_meta(POLICY_FILE_PATH)
        except Exception as e:
            logger.debug("agent_api policy fetch error for env %s: %s", environment.id, e)
            # Adapter error → use defaults (env is up but file unreadable). We do
            # NOT fail closed here because the env-core proxy edge (Phase 2) is
            # the enforcement point; an unreadable file with the env running is
            # treated as "no overrides".
            return dict(DEFAULT_POLICY)

        if not meta.exists:
            # No policy.yaml → defaults apply (read_only=true by default).
            return dict(DEFAULT_POLICY)

        raw = await AgentApiService._consume_stream(stream)
        return AgentApiService.parse_policy(raw)

    @staticmethod
    def parse_policy(raw: str) -> dict:
        """
        Parse a ``policy.yaml`` string into a normalized policy dict.

        Pure function (no I/O). Returns ``DEFAULT_POLICY`` merged with the
        parsed overrides on success, or ``FAIL_CLOSED_POLICY`` on any parse
        error / malformed structure (deny-all).
        """
        try:
            data = yaml.safe_load(raw)
        except yaml.YAMLError as e:
            logger.warning("agent_api policy.yaml parse error: %s", e)
            return dict(FAIL_CLOSED_POLICY)

        if data is None:
            # Empty file → defaults.
            return dict(DEFAULT_POLICY)
        if not isinstance(data, dict):
            logger.warning("agent_api policy.yaml top-level is not a mapping — failing closed")
            return dict(FAIL_CLOSED_POLICY)

        policy = dict(DEFAULT_POLICY)
        # Only copy known keys; ignore unknown keys silently.
        for key in (
            "read_only",
            "allowed_methods",
            "auth",
            "max_body_bytes",
            "rate_limit",
            "expose_spec",
            "allowed_paths",
        ):
            if key in data:
                policy[key] = data[key]

        # Per-user scope catalog (D6). Parsed into a normalized canonical form
        # (list of {name, description, requires}) so the grant-service catalog
        # endpoint and edge enforcement read it consistently. A malformed
        # ``scopes:`` subsection degrades to an EMPTY catalog WITHOUT failing the
        # rest of the (otherwise-valid) policy closed — only a fully unparseable
        # YAML fails closed (handled above). Absent ``scopes:`` ⇒ empty list.
        policy["scopes"] = AgentApiService._parse_scopes_catalog(data.get("scopes"))
        return policy

    @staticmethod
    def _parse_scopes_catalog(raw) -> list[dict]:
        """Normalize a ``policy.yaml`` ``scopes:`` value to a canonical catalog.

        Returns a list of ``{"name": str, "description": str | None, "requires":
        [{"method": str, "path": str}, ...]}``. This is the single canonical form
        the catalog endpoint and edge enforcement both read.

        Two authoring forms are accepted (D6):

        1. Bare ``{name: description}`` mapping (or a bare ``[name, ...]`` list) —
           a documentation-only catalog, no edge enforcement::

               scopes:
                 orders.read: "Read orders"
                 orders.write: "Create/modify orders"

        2. Rich ``{name: {description, requires: [{method, path}]}}`` mapping —
           declares method/path patterns the platform edge-enforces (a request
           matching one of ``requires`` is 403 unless the caller's grant carries
           the scope; see ``enforce_policy``)::

               scopes:
                 orders.write:
                   description: "Create/modify orders"
                   requires:
                     - { method: POST, path: /orders }
                     - { method: PUT,  path: /orders }

        Graceful: a malformed catalog (wrong types, bad entries) is skipped
        entry-by-entry and never raises — the worst case is an empty/partial
        catalog, which means "no edge enforcement," not a closed policy.
        """
        # Bare list of names → documentation-only scopes (no requires).
        if isinstance(raw, list):
            catalog: list[dict] = []
            for item in raw:
                if isinstance(item, str) and item.strip():
                    catalog.append(
                        {"name": item.strip(), "description": None, "requires": []}
                    )
            return catalog

        if not isinstance(raw, dict):
            return []

        catalog = []
        for name, spec in raw.items():
            if not isinstance(name, str) or not name.strip():
                continue
            scope_name = name.strip()

            # Form 1: name -> description string (or None / empty).
            if spec is None or isinstance(spec, str):
                description = spec.strip() if isinstance(spec, str) and spec.strip() else None
                catalog.append(
                    {"name": scope_name, "description": description, "requires": []}
                )
                continue

            # Form 2: name -> {description, requires}.
            if isinstance(spec, dict):
                desc_raw = spec.get("description")
                description = (
                    desc_raw.strip()
                    if isinstance(desc_raw, str) and desc_raw.strip()
                    else None
                )
                requires = AgentApiService._parse_scope_requires(spec.get("requires"))
                catalog.append(
                    {"name": scope_name, "description": description, "requires": requires}
                )
                continue

            # Any other shape for the entry → skip it (graceful).
        return catalog

    @staticmethod
    def _parse_scope_requires(raw) -> list[dict]:
        """Normalize a scope's ``requires:`` list to ``[{method, path}, ...]``.

        Each entry needs at least a ``path`` (a path-prefix); ``method`` is
        optional and defaults to ``*`` (any method). Method is upper-cased.
        Malformed entries are skipped (never raises).
        """
        if not isinstance(raw, list):
            return []
        out: list[dict] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            path = entry.get("path")
            if not isinstance(path, str) or not path.strip():
                continue
            method = entry.get("method")
            method_norm = (
                method.strip().upper()
                if isinstance(method, str) and method.strip()
                else "*"
            )
            out.append({"method": method_norm, "path": path.strip()})
        return out

    @staticmethod
    def _cache_policy(
        session: Session,
        environment: AgentEnvironment,
        policy: dict,
    ) -> None:
        """Persist the parsed policy onto the env row."""
        try:
            env = session.get(AgentEnvironment, environment.id)
            if env is None:
                return
            env.agent_api_policy_cache = policy
            session.add(env)
            session.commit()
            session.refresh(env)
        except Exception as e:
            logger.debug("agent_api _cache_policy failed: %s", e)

    # ------------------------------------------------------------------ #
    # Helpers                                                             #
    # ------------------------------------------------------------------ #

    @staticmethod
    async def _consume_stream(stream) -> str:
        """Read an async byte stream into a string, capped at MAX_POLICY_BYTES."""
        chunks: list[bytes] = []
        total = 0
        async for chunk in stream:
            total += len(chunk)
            if total > MAX_POLICY_BYTES:
                over = total - MAX_POLICY_BYTES
                safe = chunk[:-over] if over < len(chunk) else b""
                chunks.append(safe)
                break
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace")

    # ------------------------------------------------------------------ #
    # Policy enforcement (proxy edge)                                      #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _allowed_methods(policy: dict, token: "AgentApiToken | None") -> set[str]:
        """
        Resolve the effective allowed HTTP method set.

        Precedence: explicit ``allowed_methods`` overrides ``read_only``. A token's
        ``read_only_override`` may only NARROW (force read-only), never widen.
        """
        explicit = policy.get("allowed_methods")
        if isinstance(explicit, list) and explicit:
            methods = {m.upper() for m in explicit}
        elif policy.get("read_only", True):
            methods = {"GET", "HEAD"}
        else:
            methods = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}

        # Token override may only narrow to read-only.
        if token is not None and getattr(token, "read_only_override", False):
            methods &= {"GET", "HEAD"}
        return methods

    @staticmethod
    def _parse_rate_limit(spec: str | None) -> tuple[int, int] | None:
        """Parse ``"60/min"`` → (60, 60s). Returns None if unparseable/empty."""
        if not spec:
            return None
        try:
            count_str, _, window_str = spec.partition("/")
            count = int(count_str.strip())
            window_str = window_str.strip().lower()
            window = {"sec": 1, "second": 1, "min": 60, "minute": 60, "hour": 3600}.get(
                window_str, 60
            )
            return count, window
        except (ValueError, AttributeError):
            return None

    @staticmethod
    def enforce_policy(
        policy: dict,
        method: str,
        path: str,
        body_size: int,
        token: "AgentApiToken | None",
        hop_depth: int = 0,
        caller_scopes: list[str] | None = None,
        identity_enabled: bool = False,
    ) -> None:
        """
        Enforce the producer's policy at the proxy edge, BEFORE forwarding.

        Raises ``AgentApiPolicyError`` with the appropriate status:
          - 405: method not allowed (read_only / allowed_methods)
          - 413: body over ``max_body_bytes``
          - 429: per-token rate limit exceeded (with retry_after)
          - 403: path not in ``allowed_paths`` (or hop-depth exceeded)
          - 403: a scope-gated endpoint the caller's grant doesn't cover (D8)

        The token's ``read_only_override`` may only narrow the producer's
        policy, never widen it.

        ``caller_scopes`` is the resolved per-user grant (Phase 2) and
        ``identity_enabled`` is the producer's opt-in flag; together they gate the
        OPTIONAL edge scope enforcement (D8) — see ``_enforce_scopes``.
        """
        method = method.upper()

        # Hop-depth limit (request-loop protection backstop).
        if hop_depth > MAX_HOP_DEPTH:
            raise AgentApiPolicyError(
                f"Nested agent_api call depth exceeded ({hop_depth} > {MAX_HOP_DEPTH})",
                status_code=403,
            )

        # Method allowlist / read_only.
        allowed = AgentApiService._allowed_methods(policy, token)
        if method not in allowed:
            raise AgentApiPolicyError(
                f"Method {method} not allowed (allowed: {sorted(allowed)})",
                status_code=405,
            )

        # Body cap (before buffering downstream).
        max_body = policy.get("max_body_bytes", DEFAULT_POLICY["max_body_bytes"])
        try:
            max_body = int(max_body)
        except (ValueError, TypeError):
            max_body = DEFAULT_POLICY["max_body_bytes"]
        if max_body >= 0 and body_size > max_body:
            raise AgentApiPolicyError(
                f"Request body {body_size} exceeds max_body_bytes ({max_body})",
                status_code=413,
            )

        # Path allowlist.
        allowed_paths = policy.get("allowed_paths", ["*"])
        if isinstance(allowed_paths, list) and allowed_paths and "*" not in allowed_paths:
            normalized = path.lstrip("/")
            if not any(normalized.startswith(p.lstrip("/")) for p in allowed_paths):
                raise AgentApiPolicyError(
                    f"Path '{path}' not in allowed_paths",
                    status_code=403,
                )

        # Rate limit (per-token bucket, limit from the producer's policy).
        AgentApiService._enforce_rate_limit(policy, token)

        # Optional edge scope enforcement (D8) — defense-in-depth on top of the
        # producer's own (primary) enforcement. Last, so it never short-circuits
        # the coarse guardrails above.
        AgentApiService._enforce_scopes(
            policy, method, path, caller_scopes or [], identity_enabled
        )

    @staticmethod
    def _enforce_scopes(
        policy: dict,
        method: str,
        path: str,
        caller_scopes: list[str],
        identity_enabled: bool,
    ) -> None:
        """
        OPTIONAL edge scope enforcement (D8) — defense-in-depth, conservative.

        A scope declared in ``policy.yaml`` with a non-empty ``requires:`` list
        edge-gates the matching method/path patterns: a request matching one of
        those patterns is rejected ``403`` unless the caller's resolved grant
        carries that scope. Endpoints not matched by any ``requires`` pattern pass
        through to the producer unchanged.

        Opt-in is intentionally conservative so this NEVER hard-denies connections
        that worked before this phase (Phase-1 SECURITY rule 4):

          - Only fires when the producer enabled identity (``identity_enabled``).
            A producer that hasn't opted into identity is never edge-denied.
          - Only fires for scopes that explicitly declare ``requires:`` patterns.
            A documentation-only catalog (names + descriptions, no ``requires``)
            is never edge-enforced — the producer remains the sole enforcer (D6).

        When both conditions hold and a request matches a gated pattern, an
        anonymous / no-grant caller (empty ``caller_scopes``) IS denied — but only
        because the producer explicitly asked for it. The producer is still the
        primary enforcer; this is hardening, not a replacement.
        """
        # Conservative gate: never edge-deny a producer that hasn't opted in.
        if not identity_enabled:
            return

        scopes_catalog = policy.get("scopes")
        if not isinstance(scopes_catalog, list) or not scopes_catalog:
            return

        method = method.upper()
        normalized_path = path.lstrip("/")
        held = set(caller_scopes or [])

        for scope in scopes_catalog:
            if not isinstance(scope, dict):
                continue
            requires = scope.get("requires")
            if not isinstance(requires, list) or not requires:
                # Documentation-only scope — not edge-enforced.
                continue
            scope_name = scope.get("name")
            if not isinstance(scope_name, str) or not scope_name:
                continue

            for pattern in requires:
                if not isinstance(pattern, dict):
                    continue
                pat_method = str(pattern.get("method", "*")).upper()
                pat_path = str(pattern.get("path", "")).lstrip("/")
                method_matches = pat_method == "*" or pat_method == method
                # Segment-accurate prefix: ``/orders`` gates ``/orders`` and
                # ``/orders/123`` but NOT ``/orders-archive`` (a raw startswith
                # would over-gate the latter). Match the exact path or the path
                # followed by a ``/`` boundary.
                path_matches = bool(pat_path) and (
                    normalized_path == pat_path
                    or normalized_path.startswith(pat_path + "/")
                )
                if method_matches and path_matches:
                    # This endpoint is gated by ``scope_name``; the caller must
                    # hold it.
                    if scope_name not in held:
                        raise AgentApiPolicyError(
                            f"This endpoint requires the '{scope_name}' scope",
                            status_code=403,
                        )
                    # Caller holds it — stop checking this scope's patterns.
                    break

    @staticmethod
    def _prune_rate_limit_state(now: float) -> None:
        """Drop rate-limit buckets that have gone idle (plan D11).

        ``_rate_limit_hits`` is keyed by token id and is only ever written to on
        the request path, so without this it grows for the lifetime of the
        process — one entry per token that has ever called, including revoked
        connections and expired external keys. Runs at most once per
        ``_RATE_LIMIT_PRUNE_INTERVAL`` so the sweep cost is amortised to nothing.
        """
        global _rate_limit_last_prune
        if now - _rate_limit_last_prune < _RATE_LIMIT_PRUNE_INTERVAL:
            return
        _rate_limit_last_prune = now
        cutoff = now - _RATE_LIMIT_ENTRY_TTL
        stale = [
            token_id
            for token_id, hits in _rate_limit_hits.items()
            if not hits or hits[-1] <= cutoff
        ]
        for token_id in stale:
            _rate_limit_hits.pop(token_id, None)
        if stale:
            logger.debug(
                "Pruned %d idle agent_api rate-limit buckets (%d remaining)",
                len(stale),
                len(_rate_limit_hits),
            )

    @staticmethod
    def _enforce_rate_limit(policy: dict, token: "AgentApiToken | None") -> None:
        """Sliding-window per-token rate limit. Raises 429 with retry_after."""
        import time as _time

        # Prune FIRST, before any early return: a producer that drops
        # `rate_limit` from policy.yaml would otherwise leave its accumulated
        # buckets in the dict for the life of the process.
        now = _time.monotonic()
        AgentApiService._prune_rate_limit_state(now)

        if token is None:
            return  # anonymous (only if policy.auth != required) — no per-token bucket

        policy_rl = AgentApiService._parse_rate_limit(policy.get("rate_limit"))
        if policy_rl is None:
            return
        count, window = policy_rl
        if count <= 0:
            # Fail-closed policy (rate_limit "0/min") → always deny.
            raise AgentApiPolicyError("Rate limit is zero (deny-all)", status_code=429, retry_after=window)

        cutoff = now - window
        hits = _rate_limit_hits.setdefault(token.id, [])
        # Drop timestamps outside the window.
        hits[:] = [t for t in hits if t > cutoff]
        if len(hits) >= count:
            retry_after = max(1, int(window - (now - hits[0])))
            raise AgentApiPolicyError(
                f"Rate limit exceeded ({count}/{window}s)",
                status_code=429,
                retry_after=retry_after,
            )
        hits.append(now)

    # ------------------------------------------------------------------ #
    # Request-loop protection (deadline + hop depth)                       #
    # ------------------------------------------------------------------ #

    @staticmethod
    def next_hop_headers(incoming_headers: dict) -> dict:
        """
        Compute the deadline + hop-depth headers to forward to the producer.

        Reads the incoming deadline/hop-depth (if this call is itself nested),
        shrinks the deadline by one hop, increments the depth, and returns the
        headers to inject downstream. Raises ``AgentApiPolicyError`` (403) if the
        budget is already exhausted.
        """
        lower = {k.lower(): v for k, v in incoming_headers.items()}

        # Deadline: inherit remaining budget if present, else start fresh.
        raw_deadline = lower.get(DEADLINE_HEADER)
        try:
            deadline_ms = int(raw_deadline) if raw_deadline is not None else DEFAULT_DEADLINE_MS
        except (ValueError, TypeError):
            deadline_ms = DEFAULT_DEADLINE_MS
        deadline_ms = deadline_ms - HOP_DEADLINE_SHRINK_MS
        if deadline_ms <= 0:
            raise AgentApiPolicyError("agent_api call deadline exhausted", status_code=403)

        # Hop depth: increment.
        raw_depth = lower.get(HOP_DEPTH_HEADER)
        try:
            depth = int(raw_depth) if raw_depth is not None else 0
        except (ValueError, TypeError):
            depth = 0
        depth += 1
        if depth > MAX_HOP_DEPTH:
            raise AgentApiPolicyError(
                f"Nested agent_api call depth exceeded ({depth} > {MAX_HOP_DEPTH})",
                status_code=403,
            )

        return {
            DEADLINE_HEADER: str(deadline_ms),
            HOP_DEPTH_HEADER: str(depth),
        }

    @staticmethod
    def incoming_hop_depth(incoming_headers: dict) -> int:
        """Return the hop-depth declared by the caller (0 if absent/invalid)."""
        lower = {k.lower(): v for k, v in incoming_headers.items()}
        try:
            return int(lower.get(HOP_DEPTH_HEADER, 0))
        except (ValueError, TypeError):
            return 0
