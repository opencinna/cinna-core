from collections.abc import Generator
from datetime import UTC, datetime
from typing import Annotated, Any
import hashlib
import logging
import uuid

import jwt
from fastapi import Depends, Header, HTTPException, WebSocket, status
from fastapi.security import OAuth2PasswordBearer
from jwt.exceptions import InvalidTokenError
from pydantic import ValidationError
from sqlmodel import Session, SQLModel

from app.core import security
from app.core.config import settings
from app.core.db import engine
from app.models import TokenPayload, User
from app.services.users.access_policy_service import AccessPolicyService

logger = logging.getLogger(__name__)

reusable_oauth2 = OAuth2PasswordBearer(
    tokenUrl=f"{settings.API_V1_STR}/login/access-token"
)


def get_db() -> Generator[Session, None, None]:
    with Session(engine) as session:
        yield session


SessionDep = Annotated[Session, Depends(get_db)]
TokenDep = Annotated[str, Depends(reusable_oauth2)]


_CREDENTIALS_DETAIL = "Could not validate credentials"


class UserTokenRejected(Exception):
    """A decoded user JWT that must not authenticate.

    Raised by :func:`_authenticate_user_payload` so HTTP and non-HTTP callers
    can map it to their own failure shape (``to_http`` for routes).
    """

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail

    def to_http(self) -> HTTPException:
        headers = (
            {"WWW-Authenticate": "Bearer"}
            if self.status_code == status.HTTP_401_UNAUTHORIZED
            and self.detail == _CREDENTIALS_DETAIL
            else None
        )
        return HTTPException(
            status_code=self.status_code, detail=self.detail, headers=headers
        )


def _expired_token_exception() -> HTTPException:
    """401 for an expired user JWT: "refresh and retry" (forged stays 403)."""
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=_CREDENTIALS_DETAIL,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _authenticate_user_payload(
    session: Session, payload: dict[str, Any], *, record_use: bool = True
) -> User:
    """Resolve a decoded user JWT to its User, or raise :class:`UserTokenRejected`.

    In order: agent-env ``token_type`` reject (401), ``TokenPayload`` shape
    (403), user exists (404), account valid (400), desktop client not revoked
    (401), session version current (401). Shared by every user-JWT decode
    path so none of them can skip a step. ``record_use=False`` leaves the desktop
    client's ``last_used_at`` alone.
    """
    # Defense-in-depth for an env token minted without ``aud`` — see the
    # fence comment in ``get_current_user``. Runs before any user lookup.
    if payload.get("token_type") == "agent_env":
        raise UserTokenRejected(
            status.HTTP_401_UNAUTHORIZED,
            "Agent-environment tokens cannot be used on this endpoint",
        )
    try:
        token_data = TokenPayload(**payload)
    except ValidationError:
        raise UserTokenRejected(status.HTTP_403_FORBIDDEN, _CREDENTIALS_DETAIL)

    user = session.get(User, token_data.sub)
    if not user:
        raise UserTokenRejected(404, "User not found")
    # Per-request account validity goes through the policy service — today
    # that is exactly ``is_active``, but it is the single seam a later rule
    # (suspension, expiry, licence) has to land in, so no caller here tests
    # the flag inline.
    if not AccessPolicyService.is_account_valid(user):
        raise UserTokenRejected(400, "Inactive user")

    # Desktop-issued access tokens are stateless JWTs (15-min TTL) but
    # the originating DesktopOAuthClient row can be revoked from
    # Settings > Channels > Desktop Sessions.  Delegate to the service
    # so revocation takes effect immediately instead of waiting for the
    # access token to expire.
    if payload.get("client_kind") == "desktop":
        from app.services.desktop_auth.desktop_auth_service import (
            DesktopAuthError,
            DesktopAuthService,
        )

        try:
            DesktopAuthService.verify_active_or_raise(
                session, payload.get("external_client_id"), record_use=record_use
            )
        except DesktopAuthError as e:
            raise UserTokenRejected(status.HTTP_401_UNAUTHORIZED, e.message)

    # Session version (``sv``): bumped by password change/reset, admin set,
    # Google link wipe and sign-out-everywhere. Desktop tokens are exempt
    # (their revocation is the client row above).
    from app.services.users.user_session_service import UserSessionService

    if not UserSessionService.is_token_current(user, payload):
        raise UserTokenRejected(status.HTTP_401_UNAUTHORIZED, _CREDENTIALS_DETAIL)
    return user


def recheck_user_claims(session: Session, claims: dict[str, Any]) -> User | None:
    """The user behind already verified claims, or None once access was revoked.

    For a response that outlives its request: the token's own expiry does not
    count (same rule as ``recheck_speech_principal``). Writes nothing.
    """
    try:
        return _authenticate_user_payload(session, claims, record_use=False)
    except UserTokenRejected:
        return None


def authenticate_user_jwt(session: Session, token: str) -> tuple[User, dict[str, Any]]:
    """Decode a user JWT and resolve it to ``(user, payload)`` for HTTP callers.

    Same rules as ``CurrentUser``: expired → 401, forged / ``aud``-bearing →
    403, then :func:`_authenticate_user_payload`.
    """
    try:
        payload = jwt.decode(
            token, settings.SECRET_KEY, algorithms=[security.ALGORITHM]
        )
    except jwt.ExpiredSignatureError:
        raise _expired_token_exception()
    except InvalidTokenError as e:
        logger.error(f"Token validation failed: {type(e).__name__}: {str(e)}")
        logger.error(f"Token received: {token[:8]}...")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_CREDENTIALS_DETAIL,
        )
    try:
        return _authenticate_user_payload(session, payload), payload
    except UserTokenRejected as e:
        raise e.to_http()


def get_current_user(session: SessionDep, token: TokenDep) -> User:
    try:
        payload = jwt.decode(
            token, settings.SECRET_KEY, algorithms=[security.ALGORITHM]
        )
    except jwt.ExpiredSignatureError:
        raise _expired_token_exception()
    except InvalidTokenError as e:
        logger.error(f"Token validation failed: {type(e).__name__}: {str(e)}")
        logger.error(f"Token received: {token[:8]}...")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_CREDENTIALS_DETAIL,
        )

    # ── Load-bearing security fix ────────────────────────────────────────
    # Agent-environment tokens carry the owner id in ``sub`` (so the HMAC /
    # owner-resolution roles keep working), which would otherwise resolve them to
    # the FULL owner User with no scoping — one-container-compromise =
    # full-account-takeover. An env token authenticates ONLY via
    # ``AgentEnvContextDep`` and must never satisfy ``CurrentUser``.
    #
    # PRIMARY GATE (decode-time): the minted env token carries ``aud ==
    # "agent_env"``. ``jwt.decode`` above passes no ``audience=``, so PyJWT
    # raises ``InvalidAudienceError`` (an ``InvalidTokenError``) on any
    # aud-bearing token → caught above → 403. This is the SAME mechanism that
    # already rejects the ``aud="agent_api_caller"`` identity token (which has
    # ``sub=owner_id`` and NO ``token_type`` claim), and it is what actually
    # stops the real minted env token (so the env reject does NOT reach the
    # ``token_type`` block below for a well-formed token).
    #
    # ⚠️ DO NOT add ``options={"verify_aud": False}`` to the decode above to make
    # the ``token_type`` 401 path "fire": that would also disable audience
    # verification for the ``agent_api_identity`` token (``aud`` + ``sub=owner``,
    # no ``token_type``), letting it resolve to the FULL owner here and
    # reintroducing the exact privilege-escalation this guards against — for a
    # different token. The decode-time ``aud`` rejection must stay the gate.
    #
    # SECONDARY GATE (defense-in-depth): an explicit ``token_type`` reject in
    # case an env token is ever minted without ``aud`` (or PyJWT's aud handling
    # changes). Runs BEFORE any ``session.get(User, ...)``. Real user / CLI /
    # desktop tokens carry neither ``aud`` nor ``token_type == "agent_env"`` and
    # are unaffected. (The reject itself lives in ``_authenticate_user_payload``.)
    try:
        return _authenticate_user_payload(session, payload)
    except UserTokenRejected as e:
        raise e.to_http()


CurrentUser = Annotated[User, Depends(get_current_user)]

optional_oauth2 = OAuth2PasswordBearer(
    tokenUrl=f"{settings.API_V1_STR}/login/access-token", auto_error=False
)


def get_optional_current_user(
    session: SessionDep,
    token: Annotated[str | None, Depends(optional_oauth2)],
) -> User | None:
    """The signed-in user when the request carries a token ``CurrentUser`` accepts.

    For public endpoints that behave differently for a signed-in caller. A
    missing token, or one ``get_current_user`` rejects (expired, revoked,
    agent-env, inactive user), resolves to None: the caller is treated as
    anonymous, never failed.
    """
    if not token:
        return None
    try:
        return get_current_user(session, token)
    except HTTPException:
        return None


OptionalCurrentUser = Annotated[User | None, Depends(get_optional_current_user)]


def get_current_active_superuser(current_user: CurrentUser) -> User:
    if not current_user.is_superuser:
        raise HTTPException(
            status_code=403, detail="The user doesn't have enough privileges"
        )
    return current_user


def require_developer(current_user: CurrentUser) -> User:
    """Allow only ``agent-developer`` or ``admin`` roles.

    Phase 3 — used as ``dependencies=[Depends(require_developer)]`` on
    routes that mutate agents, bundles, or sessions in building mode,
    and on publish-bundle endpoints.  Layered on top of any ownership
    checks the routes already perform.

    Superusers always pass — they implicitly hold admin privileges
    even if their stored ``role`` ever drifts (defense-in-depth).
    """
    # Imported lazily to avoid a circular import at module load
    # (services may import from app.models which imports deps in a few
    # edge cases during test collection).
    from app.services.users.role_service import RoleService

    try:
        RoleService.require_developer(current_user)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    return current_user


CurrentDeveloper = Annotated[User, Depends(require_developer)]


# ── Guest share context ─────────────────────────────────────────────────


class GuestShareContext(SQLModel):
    """
    Context object for guest share access.

    Returned by ``get_current_user_or_guest`` when the JWT token
    has ``role == "chat-guest"`` (anonymous guest access).
    """
    guest_share_id: uuid.UUID
    agent_id: uuid.UUID
    owner_id: uuid.UUID
    is_anonymous: bool  # True if JWT role=chat-guest, False if grant-based
    user_id: uuid.UUID | None = None  # Set for grant-based access, None for anonymous


def get_current_user_or_guest(
    session: SessionDep, token: TokenDep
) -> User | GuestShareContext:
    """
    Resolve the current caller as either a User or a GuestShareContext.

    - If the JWT has ``role == "chat-guest"`` and ``token_type == "guest_share"``,
      the caller is an anonymous guest. The JWT claims are validated and
      returned as a ``GuestShareContext``.
    - Otherwise, the token is treated as a regular user JWT and resolved
      via ``get_current_user`` logic.
    """
    try:
        payload = jwt.decode(
            token, settings.SECRET_KEY, algorithms=[security.ALGORITHM]
        )
    except jwt.ExpiredSignatureError:
        raise _expired_token_exception()
    except InvalidTokenError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Could not validate credentials",
        )

    role = payload.get("role")
    token_type = payload.get("token_type")

    # Defense-in-depth: an agent-environment token must never resolve to the
    # owner User on this alternate decode path either (sessions/files/messages/
    # workspace routes use this dep). A well-formed env token is already rejected
    # at decode above (its ``aud`` claim → ``InvalidAudienceError`` → 403, same
    # as get_current_user); this is the secondary ``token_type`` gate for a
    # hypothetical no-aud env token. Mirrors the reject in get_current_user.
    if token_type == "agent_env":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Agent-environment tokens cannot be used on this endpoint",
        )

    if role == "chat-guest" and token_type == "guest_share":
        # Guest share JWT — build GuestShareContext from claims
        try:
            return GuestShareContext(
                guest_share_id=uuid.UUID(payload["sub"]),
                agent_id=uuid.UUID(payload["agent_id"]),
                owner_id=uuid.UUID(payload["owner_id"]),
                is_anonymous=True,
                user_id=None,
            )
        except (KeyError, ValueError) as e:
            logger.error(f"Invalid guest share JWT claims: {e}")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Could not validate credentials",
            )

    # Regular user JWT — the same resolution ``CurrentUser`` applies
    # (account validity, desktop revocation, session version).
    try:
        return _authenticate_user_payload(session, payload)
    except UserTokenRejected as e:
        raise e.to_http()


CurrentUserOrGuest = Annotated[
    User | GuestShareContext, Depends(get_current_user_or_guest)
]


# ── Webapp chat context ────────────────────────────────────────────────


class WebappChatContext(SQLModel):
    """
    Context object for webapp chat access.

    Returned by ``get_webapp_chat_user`` when the JWT token
    has ``role == "webapp-viewer"`` (webapp share access).
    """
    webapp_share_id: uuid.UUID
    agent_id: uuid.UUID
    owner_id: uuid.UUID


def get_webapp_chat_user(
    session: SessionDep, token: str = Depends(OAuth2PasswordBearer(tokenUrl="token", auto_error=False)),
) -> WebappChatContext:
    """
    Resolve the current caller as a WebappChatContext from a webapp-viewer JWT.
    """
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
        )

    try:
        payload = jwt.decode(
            token, settings.SECRET_KEY, algorithms=[security.ALGORITHM]
        )
    except InvalidTokenError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Could not validate credentials",
        )

    role = payload.get("role")
    token_type = payload.get("token_type")

    if role != "webapp-viewer" or token_type != "webapp_share":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid token type for webapp chat",
        )

    try:
        return WebappChatContext(
            webapp_share_id=uuid.UUID(payload["sub"]),
            agent_id=uuid.UUID(payload["agent_id"]),
            owner_id=uuid.UUID(payload["owner_id"]),
        )
    except (KeyError, ValueError) as e:
        logger.error(f"Invalid webapp chat JWT claims: {e}")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Could not validate credentials",
        )


CurrentWebappChatUser = Annotated[WebappChatContext, Depends(get_webapp_chat_user)]


# ── CLI token context ──────────────────────────────────────────────────


class CLIContext(SQLModel):
    """
    Context object for CLI-authenticated routes.

    Returned by ``get_cli_context`` when the Bearer token is a valid CLI JWT.
    The CLI token is scoped to one agent and one user.

    Uses ``Any`` for agent/environment/cli_token to avoid circular imports
    with models that depend on deps indirectly.
    """
    user: User
    agent: Any  # Agent
    environment: Any | None  # AgentEnvironment | None
    cli_token: Any  # CLIToken


def _ensure_utc(dt: datetime) -> datetime:
    """Ensure a datetime is timezone-aware (UTC). Handles naive datetimes from DB."""
    if dt.tzinfo is None:
        from datetime import timezone
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _resolve_cli_context(db: Session, raw_token: str) -> CLIContext:
    """
    Shared CLI JWT → CLIContext resolution used by both the HTTP and
    WebSocket deps.

    Decodes and validates the token, loads the agent/user/environment,
    bumps the rolling expiry, and returns the context. Raises
    ``CLIAuthError`` on any failure so each dep can translate to its
    own error channel (HTTPException vs WS close code).
    """
    from sqlmodel import select

    from app.models import Agent, AgentEnvironment
    from app.models.cli.cli_token import CLIToken
    from app.services.cli.cli_auth import CLIAuthError, CLIAuthService
    from app.services.environments.workspace_switch import prefer_in_use

    # Decode JWT
    try:
        payload = CLIAuthService.decode_cli_jwt(raw_token)
    except ValueError as e:
        raise CLIAuthError("invalid_token", str(e))

    # Reject account tokens on per-agent routes: an account token is a
    # mint/discover-only credential and must never satisfy a per-agent context
    # (structural guarantee for the account-token capability exclusions).
    if payload.get("token_type") != "cli":
        raise CLIAuthError("invalid_token", "Account token cannot be used on a per-agent route")

    try:
        token_id = uuid.UUID(payload["sub"])
    except (KeyError, ValueError):
        raise CLIAuthError("invalid_token", "Invalid CLI token payload")

    cli_token = db.get(CLIToken, token_id)
    if not cli_token:
        raise CLIAuthError("not_found", "CLI token not found")
    if cli_token.is_revoked:
        raise CLIAuthError("revoked", "CLI token has been revoked")
    if _ensure_utc(cli_token.expires_at) < datetime.now(UTC):
        raise CLIAuthError("expired", "CLI token has expired")

    agent = db.get(Agent, cli_token.agent_id)
    if not agent:
        raise CLIAuthError("agent_missing", "Agent not found")
    if agent.owner_id != cli_token.owner_id:
        raise CLIAuthError("ownership_mismatch", "Token ownership mismatch")

    user = db.get(User, cli_token.owner_id)
    if not user or not user.is_active:
        raise CLIAuthError("user_inactive", "User not found or inactive")

    env_stmt = select(AgentEnvironment).where(
        AgentEnvironment.agent_id == agent.id,
        AgentEnvironment.is_active == True,  # noqa: E712
    ).order_by(prefer_in_use(agent))
    environment = db.exec(env_stmt).first()

    # Roll expiry + mark env activity so the suspension scheduler holds off
    CLIAuthService.refresh_token_usage(db, cli_token, environment)

    return CLIContext(
        user=user,
        agent=agent,
        environment=environment,
        cli_token=cli_token,
    )


def get_cli_context(token: TokenDep, db: SessionDep) -> CLIContext:
    """
    Validate a CLI JWT (HTTP) and return the CLI context.

    CLI-auth errors are surfaced as 401/403/404 HTTPExceptions depending
    on the failure reason.
    """
    from app.services.cli.cli_auth import CLIAuthError

    try:
        return _resolve_cli_context(db, token)
    except CLIAuthError as e:
        if e.reason == "agent_missing":
            code = status.HTTP_404_NOT_FOUND
        elif e.reason == "ownership_mismatch":
            code = status.HTTP_403_FORBIDDEN
        else:
            code = status.HTTP_401_UNAUTHORIZED
        raise HTTPException(status_code=code, detail=e.message)


CLIContextDep = Annotated[CLIContext, Depends(get_cli_context)]


async def get_cli_context_ws(websocket: WebSocket, db: SessionDep) -> CLIContext:
    """
    WebSocket variant of ``get_cli_context``.

    Extracts the CLI JWT from the WS handshake (Authorization header or
    ``?token=`` query param). On auth failure raises ``WebSocketException``,
    which Starlette's default handler turns into a clean close (code 1008 /
    403 pre-accept). Note: we must NOT raise ``WebSocketDisconnect`` here —
    Starlette has no handler for it, so it bubbles up as an unhandled
    "Exception in ASGI application" traceback even though the connection is
    correctly rejected.
    """
    from starlette.exceptions import WebSocketException

    from app.services.cli.cli_auth import CLIAuthError, CLIAuthService

    async def _close_and_raise(reason: str) -> None:
        # WebSocket close reason frames are capped at 123 bytes.
        raise WebSocketException(code=1008, reason=reason[:123])

    try:
        raw_token = CLIAuthService.decode_cli_jwt_from_websocket(websocket)
    except ValueError as e:
        await _close_and_raise(str(e))

    try:
        return _resolve_cli_context(db, raw_token)
    except CLIAuthError as e:
        await _close_and_raise(e.message)


CLIContextWSDep = Annotated[CLIContext, Depends(get_cli_context_ws)]


# ── Account CLI token context ──────────────────────────────────────────


class AccountCLIContext(SQLModel):
    """
    Context object for account-CLI-authenticated routes.

    Returned by ``get_account_cli_context`` when the Bearer token is a valid
    *account* CLI JWT (``token_type == "cli-account"``). An account token has
    no single agent — it is a mint/discover-only credential. It is wired to
    exactly the ``/account/*`` routes and is rejected by the per-agent CLI
    context dep, so it physically cannot reach sync/exec/credential routes.

    Read that last sentence as a statement about *this token*, not about its
    holder. ``POST /cli/account/desktop-token`` exchanges an account token for a
    desktop session, which is an ordinary user JWT and reaches all of those
    routes; ``AccountCLIService.exchange_for_desktop_token`` carries the security
    position on why that is allowed. Anyone reasoning about the blast radius of a
    leaked ``account.json`` needs both halves.

    Uses ``Any`` for ``cli_token`` to avoid circular imports with models.
    """
    user: User
    cli_token: Any  # CLIToken with token_type == "cli-account"


def _resolve_account_cli_context(db: Session, raw_token: str) -> AccountCLIContext:
    """
    Resolve an account CLI JWT → ``AccountCLIContext``.

    Decodes the token, *requires* ``token_type == "cli-account"`` (rejects
    per-agent ``"cli"`` tokens), loads the token row and active user, and rolls
    the 7-day expiry (no environment to keep alive for an account token).
    Raises ``CLIAuthError`` on any failure.
    """
    from app.models.cli.cli_token import CLIToken
    from app.services.cli.cli_auth import CLIAuthError, CLIAuthService

    try:
        payload = CLIAuthService.decode_cli_jwt(raw_token)
    except ValueError as e:
        raise CLIAuthError("invalid_token", str(e))

    if payload.get("token_type") != "cli-account":
        raise CLIAuthError("invalid_token", "Not an account CLI token")

    try:
        token_id = uuid.UUID(payload["sub"])
    except (KeyError, ValueError):
        raise CLIAuthError("invalid_token", "Invalid CLI token payload")

    cli_token = db.get(CLIToken, token_id)
    if not cli_token:
        raise CLIAuthError("not_found", "CLI token not found")
    if cli_token.token_type != "cli-account":
        raise CLIAuthError("invalid_token", "Not an account CLI token")
    if cli_token.is_revoked:
        raise CLIAuthError("revoked", "CLI token has been revoked")
    if _ensure_utc(cli_token.expires_at) < datetime.now(UTC):
        raise CLIAuthError("expired", "CLI token has expired")

    user = db.get(User, cli_token.owner_id)
    if not user or not user.is_active:
        raise CLIAuthError("user_inactive", "User not found or inactive")

    # Roll the rolling 7-day expiry. Account tokens have no environment, so the
    # env-keepalive arg is None.
    CLIAuthService.refresh_token_usage(db, cli_token, environment=None)

    return AccountCLIContext(user=user, cli_token=cli_token)


def get_account_cli_context(token: TokenDep, db: SessionDep) -> AccountCLIContext:
    """
    Validate an account CLI JWT (HTTP) and return the account CLI context.

    CLI-auth errors are surfaced as 401 HTTPExceptions.
    """
    from app.services.cli.cli_auth import CLIAuthError

    try:
        return _resolve_account_cli_context(db, token)
    except CLIAuthError as e:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=e.message)


AccountCLIContextDep = Annotated[AccountCLIContext, Depends(get_account_cli_context)]


# ── Agent-environment scoped token context ─────────────────────────────


class AgentEnvContext(SQLModel):
    """
    Context object for agent-environment-authenticated routes (env→backend
    callbacks: task tools, knowledge query, security-event report, env
    file/spec callbacks).

    Returned by ``get_agent_env_context`` when the Bearer token is a valid,
    scoped agent-environment JWT (``token_type == "agent_env"``). The token is
    bound to exactly one ``(env_id, agent_id, owner_id)`` triple — every handler
    must operate strictly on ``ctx.environment`` / ``ctx.agent`` / ``ctx.owner``
    and never on an arbitrary caller-supplied id outside that scope.

    Uses ``Any`` for agent/environment to avoid circular imports with models
    that depend on deps indirectly.
    """
    environment: Any  # AgentEnvironment
    agent: Any         # Agent
    owner: User


class AgentEnvAuthError(Exception):
    """Raised by ``_resolve_agent_env_context`` on any auth failure.

    ``reason`` drives the HTTP status mapping in the wrapper deps:
    - ``env_mismatch`` / ``agent_mismatch`` → 403 (scope violation)
    - ``env_missing`` / ``owner_missing``   → 404
    - everything else (decode / type / revoked / expired / empty) → 401
    """

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        self.message = message
        super().__init__(message)


def _resolve_agent_env_context(
    db: Session,
    raw_token: str,
    env_id_header: str | None = None,
    path_env_id: uuid.UUID | None = None,
) -> AgentEnvContext:
    """
    Resolve a scoped agent-environment JWT → ``AgentEnvContext``.

    Steps (fail-closed — any failure raises ``AgentEnvAuthError``):

    1. Decode the JWT with ``audience="agent_env"`` and require
       ``token_type == "agent_env"``.  (New-format token path.)
    2. Resolve the bound ``env_id`` from the claim; if an ``X-Agent-Env-Id``
       header and/or a path ``{id}`` are present, require them to match it.
    3. Load the environment; verify the presented token against the env's
       ``auth_token_hash`` (authoritative) or — during the grace window, when the
       hash is still NULL — against ``config["auth_token"]`` verbatim. A hash
       mismatch means the token was rotated/revoked → 401.
    4. Load the agent and assert the ``agent_id`` claim matches ``env.agent_id``.
    5. Load the active owner ``User``.

    **Back-compat (grace window):** an OLD-format env token (a plain owner JWT
    minted before the scoping change — no ``token_type``/``aud``/``env_id``
    claims) is accepted only when ``settings.AGENT_ENV_TOKEN_ACCEPT_LEGACY`` is
    True AND an ``X-Agent-Env-Id`` header (or path ``{id}``) is supplied to
    locate the env, then verified by verbatim ``config["auth_token"]`` compare.
    This keeps already-running containers (knowledge + env callbacks, which
    already send the header) working until the deploy-time bulk rebuild rotates
    them. After the window, set the flag False to accept new-format only.
    """
    from app.models import Agent, AgentEnvironment

    if not raw_token:
        raise AgentEnvAuthError("invalid_token", "Missing authentication token")

    # Parse the env-id header / path once (used by both new- and old-format
    # paths). A malformed header is NOT fatal on its own: for a new-format token
    # the env_id claim is authoritative, so we simply ignore an unparseable
    # header. It IS fatal on the legacy path (the header is the only locator
    # there) — that case is handled below.
    header_env_id: uuid.UUID | None = None
    if env_id_header:
        try:
            header_env_id = uuid.UUID(env_id_header)
        except (ValueError, AttributeError):
            header_env_id = None

    # ── New-format token: decode with audience + token_type gate ─────────
    try:
        payload = jwt.decode(
            raw_token,
            settings.SECRET_KEY,
            algorithms=[security.ALGORITHM],
            audience="agent_env",
        )
        is_new_format = payload.get("token_type") == "agent_env"
    except InvalidTokenError:
        # Could not decode as a new-format env token (wrong/absent audience,
        # expired, bad signature, …). Fall through to the legacy path, which
        # itself re-decodes without an audience requirement.
        payload = None
        is_new_format = False

    if is_new_format:
        try:
            claim_env_id = uuid.UUID(payload["env_id"])
        except (KeyError, ValueError, TypeError):
            raise AgentEnvAuthError("invalid_token", "Invalid env token payload")

        # Header / path must match the bound env (when supplied).
        if header_env_id is not None and header_env_id != claim_env_id:
            raise AgentEnvAuthError(
                "env_mismatch", "X-Agent-Env-Id does not match the token's environment"
            )
        if path_env_id is not None and path_env_id != claim_env_id:
            raise AgentEnvAuthError(
                "env_mismatch", "Path environment id does not match the token's environment"
            )

        env = db.get(AgentEnvironment, claim_env_id)
        if not env:
            raise AgentEnvAuthError("env_missing", "Environment not found")

        # Revocation / rotation gate.
        if env.auth_token_hash:
            presented_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
            if presented_hash != env.auth_token_hash:
                raise AgentEnvAuthError(
                    "invalid_token", "Env token has been rotated or revoked"
                )
        else:
            # Hash not yet set (env not rotated since deploy) — fall back to the
            # verbatim compare against the stored raw token.
            stored = (env.config or {}).get("auth_token")
            if not stored or stored != raw_token:
                raise AgentEnvAuthError("invalid_token", "Invalid env token")

        agent = db.get(Agent, env.agent_id)
        if not agent:
            raise AgentEnvAuthError("env_missing", "Agent not found")
        if payload.get("agent_id") != str(env.agent_id):
            raise AgentEnvAuthError(
                "agent_mismatch", "Env token agent does not match the environment"
            )

        owner = db.get(User, agent.owner_id)
        if not owner or not owner.is_active:
            raise AgentEnvAuthError("owner_missing", "Owner not found or inactive")

        return AgentEnvContext(environment=env, agent=agent, owner=owner)

    # ── Legacy / grace-window path ───────────────────────────────────────
    # An old-format env token is an ordinary owner JWT (sub=owner_id, no env
    # claims). We cannot identify the env from the token, so it MUST present an
    # X-Agent-Env-Id header (or a path {id}) and is verified by the verbatim
    # config compare (the exact behavior of the two legacy deps this replaces).
    if not settings.AGENT_ENV_TOKEN_ACCEPT_LEGACY:
        raise AgentEnvAuthError("invalid_token", "Invalid env token")

    locator_env_id = header_env_id if header_env_id is not None else path_env_id
    if locator_env_id is None:
        raise AgentEnvAuthError("invalid_token", "Missing X-Agent-Env-Id header")
    if header_env_id is not None and path_env_id is not None and header_env_id != path_env_id:
        raise AgentEnvAuthError("env_mismatch", "Environment id mismatch")

    # On the legacy path the caller is unauthenticated until the verbatim token
    # compare succeeds, so a missing env / agent is reported as 401 (not 404) to
    # avoid leaking environment existence — exactly the behavior of the two
    # legacy deps this path preserves.
    env = db.get(AgentEnvironment, locator_env_id)
    if not env:
        raise AgentEnvAuthError("invalid_token", "Invalid environment ID")

    stored = (env.config or {}).get("auth_token")
    if not stored or stored != raw_token:
        raise AgentEnvAuthError("invalid_token", "Invalid env token")

    agent = db.get(Agent, env.agent_id)
    if not agent:
        raise AgentEnvAuthError("invalid_token", "Invalid environment")

    owner = db.get(User, agent.owner_id)
    if not owner or not owner.is_active:
        raise AgentEnvAuthError("invalid_token", "Invalid environment owner")

    return AgentEnvContext(environment=env, agent=agent, owner=owner)


def get_agent_env_context(
    token: TokenDep,
    db: SessionDep,
    x_agent_env_id: Annotated[str | None, Header()] = None,
) -> AgentEnvContext:
    """
    Validate a scoped agent-environment JWT (HTTP) and return its context.

    The single env-auth mechanism for env→backend callbacks. Replaces the two
    legacy duplicate deps (``verify_agent_auth_token`` in knowledge.py and
    ``_verify_env_agent_auth`` in environments.py).

    For routes that carry the env in a path ``{id}`` param, the handler keeps a
    one-line ``if ctx.environment.id != id: 403`` check (the dep cannot see the
    path param generically); header-only routes are fully covered here.
    """
    try:
        return _resolve_agent_env_context(db, token, env_id_header=x_agent_env_id)
    except AgentEnvAuthError as e:
        if e.reason in ("env_mismatch", "agent_mismatch"):
            code = status.HTTP_403_FORBIDDEN
        elif e.reason in ("env_missing", "owner_missing"):
            code = status.HTTP_404_NOT_FOUND
        else:
            code = status.HTTP_401_UNAUTHORIZED
        raise HTTPException(status_code=code, detail=e.message)


AgentEnvContextDep = Annotated[AgentEnvContext, Depends(get_agent_env_context)]


# ── Environment console (web terminal + logs) WS context ───────────────


class EnvConsoleContext(SQLModel):
    """
    Context object for environment-console WebSocket routes (web terminal /
    logs follow).

    Returned by ``get_env_console_context_ws`` after the platform JWT in
    ``?token=`` is validated and the user is confirmed to own (or superuser-
    access) the environment. ``Any`` is used for agent/environment to avoid a
    circular import with models that depend on deps indirectly.
    """
    user: User
    agent: Any  # Agent
    environment: Any  # AgentEnvironment
    raw_token: str  # platform JWT — re-checked each heartbeat for expiry/revocation


# Scoped token types/roles that must NEVER be accepted on a console socket:
# guest-share and webapp-viewer JWTs are narrowly scoped to chat and must not
# be promotable to a full shell / logs stream (defense-in-depth on top of the
# ownership + role checks below).
_DISALLOWED_CONSOLE_TOKEN_TYPES = {"guest_share", "webapp_share", "agent_env"}
_DISALLOWED_CONSOLE_ROLES = {"chat-guest", "webapp-viewer"}


def _resolve_platform_token(
    db: Session,
    raw_token: str,
    *,
    disallowed_types: frozenset[str] | set[str] = frozenset(_DISALLOWED_CONSOLE_TOKEN_TYPES),
    check_account_valid: bool = False,
) -> tuple[User, dict[str, Any]]:
    """Decode a platform access JWT and return ``(user, payload)``.

    Mirrors the validation in ``get_current_user`` (including expiry and
    desktop-token revocation) but raises plain ``ValueError`` so WS callers can
    translate it to a close code. HTTP callers should keep using
    ``get_current_user``.

    Defense-in-depth: explicitly rejects scoped guest-share / webapp-viewer
    tokens by ``token_type``/``role`` rather than relying solely on a ``sub``
    mismatch (those tokens carry a share id in ``sub``, not a user id).
    ``check_account_valid`` adds the ``AccessPolicyService`` gate
    ``get_current_user`` applies (the console path predates it and keeps its
    ``is_active`` check unchanged).
    """
    try:
        payload = jwt.decode(
            raw_token, settings.SECRET_KEY, algorithms=[security.ALGORITHM]
        )
        token_data = TokenPayload(**payload)
    except (InvalidTokenError, ValidationError) as e:
        raise ValueError("Could not validate credentials") from e

    # Scope assertion — a full platform access token carries neither of these.
    if payload.get("token_type") in disallowed_types:
        raise ValueError("Token type not allowed for this endpoint")
    if payload.get("role") in _DISALLOWED_CONSOLE_ROLES:
        raise ValueError("Token role not allowed for this endpoint")

    user = db.get(User, token_data.sub)
    if not user:
        raise ValueError("User not found")
    if not user.is_active:
        raise ValueError("Inactive user")
    if check_account_valid and not AccessPolicyService.is_account_valid(user):
        raise ValueError("Inactive user")

    # Honour desktop-token revocation the same way get_current_user does.
    if payload.get("client_kind") == "desktop":
        from app.services.desktop_auth.desktop_auth_service import (
            DesktopAuthError,
            DesktopAuthService,
        )

        try:
            DesktopAuthService.verify_active_or_raise(
                db, payload.get("external_client_id")
            )
        except DesktopAuthError as e:
            raise ValueError(e.message) from e

    # Session version, same as ``get_current_user`` (desktop tokens exempt).
    from app.services.users.user_session_service import UserSessionService

    if not UserSessionService.is_token_current(user, payload):
        raise ValueError("Could not validate credentials")

    return user, payload


def _resolve_platform_user_from_token(db: Session, raw_token: str) -> User:
    """``_resolve_platform_token`` for the environment consoles (user only)."""
    return _resolve_platform_token(db, raw_token)[0]


# ── Desktop agent git smart-HTTP auth ─────────────────────────────────


class GitHttpAuthError(Exception):
    """Any failure to authenticate a ``/git/...`` request. The route answers
    401 with a Basic challenge whatever the reason, so a git client can retry
    with credentials and nothing about the token is disclosed."""


# Scoped tokens that never authenticate git: agent-environment, A2A agent
# access, guest-share and webapp-viewer tokens.
_DISALLOWED_GIT_TOKEN_TYPES = {"agent_env", "agent", "guest_share", "webapp_share"}


def _git_http_token(authorization: str | None) -> str:
    """The token from ``Authorization: Bearer <t>`` or ``Basic`` (password = token)."""
    import base64
    import binascii

    if not authorization:
        raise GitHttpAuthError("Missing credentials")
    scheme, _, value = authorization.strip().partition(" ")
    value = value.strip()
    if scheme.lower() == "bearer" and value:
        return value
    if scheme.lower() == "basic" and value:
        try:
            decoded = base64.b64decode(value, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError) as e:
            raise GitHttpAuthError("Malformed Basic credentials") from e
        _username, sep, password = decoded.partition(":")
        if sep and password:
            return password
    raise GitHttpAuthError("Unsupported credentials")


def resolve_git_http_user(db: Session, authorization: str | None) -> User:
    """Resolve the person behind a git smart-HTTP request (desktop agents).

    No new token type: the existing resolvers decide. A per-agent CLI token
    (``token_type == "cli"``) resolves to the agent's owner, an account CLI
    token to its user, and anything else must be a platform access JWT (web or
    desktop; desktop revocation honoured). Audience-bearing tokens (agent-env,
    agent-api identity) already fail the decode below. Raises
    :class:`GitHttpAuthError` on any failure.

    Not ``CurrentUser``: ``get_current_user`` answers 403/404 for bad tokens and
    would look a CLI token id up as a user id.
    """
    from app.services.cli.cli_auth import CLIAuthError

    token = _git_http_token(authorization)
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[security.ALGORITHM])
    except InvalidTokenError as e:
        raise GitHttpAuthError("Could not validate credentials") from e

    token_type = payload.get("token_type")
    if token_type in _DISALLOWED_GIT_TOKEN_TYPES:
        raise GitHttpAuthError("Token type not allowed")
    try:
        if token_type == "cli":
            user = _resolve_cli_context(db, token).user
        elif token_type == "cli-account":
            user = _resolve_account_cli_context(db, token).user
        elif token_type is None:
            user = _resolve_platform_user_from_token(db, token)
        else:
            raise GitHttpAuthError("Token type not allowed")
    except (CLIAuthError, ValueError) as e:
        raise GitHttpAuthError(str(e)) from e
    if not AccessPolicyService.is_account_valid(user):
        raise GitHttpAuthError("Inactive user")
    return user


def _extract_ws_token(websocket: WebSocket) -> str:
    """Extract a platform JWT from a WS handshake (Authorization header or
    ``?token=`` query param). Raises ``ValueError`` when absent."""
    auth_header = websocket.headers.get("authorization") or websocket.headers.get(
        "Authorization"
    )
    if auth_header:
        parts = auth_header.split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
    token = websocket.query_params.get("token")
    if token:
        return token.strip()
    raise ValueError("Missing authentication token")


def get_env_console_context_ws(require_terminal: bool):
    """Build a WebSocket auth dependency for environment-console routes.

    Returns a FastAPI dependency callable that validates the platform JWT from
    ``?token=``, loads the environment named by the ``{id}`` path param, enforces
    owner/superuser access, and — when ``require_terminal`` is True — additionally
    requires the ``agent-developer`` role (or superuser). On any failure it
    raises ``WebSocketException`` (code 1008), which Starlette's default
    handler turns into a clean close / 403 — mirrors ``get_cli_context_ws``.
    Raising ``WebSocketDisconnect`` here would bubble up as an unhandled
    "Exception in ASGI application" traceback (Starlette has no handler for it).
    """

    async def _dep(websocket: WebSocket, db: SessionDep) -> EnvConsoleContext:
        from starlette.exceptions import WebSocketException

        from app.services.environments.environment_service import (
            EnvironmentService,
            EnvironmentNotFoundError,
            AgentNotFoundError,
            EnvironmentPermissionDeniedError,
        )
        from app.services.users.role_service import RoleService

        async def _close_and_raise(reason: str) -> None:
            # WebSocket close reason frames are capped at 123 bytes.
            raise WebSocketException(code=1008, reason=reason[:123])

        # 1. Resolve user from the platform JWT
        try:
            raw_token = _extract_ws_token(websocket)
            user = _resolve_platform_user_from_token(db, raw_token)
        except ValueError as e:
            await _close_and_raise(str(e))

        # 2. Resolve env id from the path param
        env_id_raw = websocket.path_params.get("id")
        try:
            env_id = uuid.UUID(str(env_id_raw))
        except (ValueError, TypeError):
            await _close_and_raise("Invalid environment id")

        # 3. Ownership / superuser access check
        try:
            environment, agent = EnvironmentService.get_environment_with_access_check(
                session=db,
                env_id=env_id,
                user_id=user.id,
                is_superuser=user.is_superuser,
            )
        except (
            EnvironmentNotFoundError,
            AgentNotFoundError,
            EnvironmentPermissionDeniedError,
        ) as e:
            # Do not leak existence — a non-owner gets the same 1008 close.
            await _close_and_raise(str(e) or "Access denied")

        # 4. Terminal gate: developer/superuser only
        if require_terminal and not RoleService.is_developer(user):
            await _close_and_raise("Terminal access requires the agent-developer role")

        return EnvConsoleContext(
            user=user,
            agent=agent,
            environment=environment,
            raw_token=raw_token,
        )

    return _dep


# ── Voice transcription relay (WS /speech/stream) ─────────────────────

# Scoped tokens that never open a speech session (plan D2): agent-environment,
# A2A agent access, guest-share and webapp-viewer tokens.
_DISALLOWED_SPEECH_TOKEN_TYPES = frozenset(
    {"guest_share", "webapp_share", "agent_env", "agent"}
)


class SpeechPrincipal(SQLModel):
    """Who opened a speech session. Holds no token and no DB object."""

    user_id: uuid.UUID
    # ``desktop`` / ``mobile`` / ``None`` (web session token).
    client_kind: str | None = None
    external_client_id: str | None = None
    # ``User.session_version`` at the upgrade, for non-desktop tokens; the
    # periodic recheck ends the session once it moves. ``None`` for desktop.
    session_version: int | None = None


def _extract_bearer_header(websocket: WebSocket) -> str:
    """The token from ``Authorization: Bearer <t>``. Header only: the speech
    route never reads ``?token=``, so no secret ever sits in its URL."""
    auth_header = websocket.headers.get("authorization") or ""
    scheme, _, value = auth_header.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        raise ValueError("Missing authentication token")
    return value.strip()


async def get_speech_principal_ws(websocket: WebSocket) -> SpeechPrincipal:
    """Authenticate a speech WebSocket at the upgrade.

    Opens its own short DB session instead of ``SessionDep`` so nothing holds a
    pool connection for the socket's lifetime. Any failure raises
    ``WebSocketException(1008)`` before ``accept`` (Starlette closes cleanly).
    """
    from starlette.exceptions import WebSocketException

    from app.core import db as core_db

    try:
        raw_token = _extract_bearer_header(websocket)
        with core_db.create_session() as db:
            user, payload = _resolve_platform_token(
                db,
                raw_token,
                disallowed_types=_DISALLOWED_SPEECH_TOKEN_TYPES,
                check_account_valid=True,
            )
            user_id = user.id
            client_kind = payload.get("client_kind") or None
            session_version = (
                None if client_kind == "desktop" else user.session_version
            )
    except ValueError as e:
        raise WebSocketException(code=1008, reason=str(e)[:123])
    return SpeechPrincipal(
        user_id=user_id,
        client_kind=client_kind,
        external_client_id=payload.get("external_client_id") or None,
        session_version=session_version,
    )


def recheck_speech_principal(principal: SpeechPrincipal) -> bool:
    """Is the session's principal still allowed? (periodic mid-session check)

    The access token itself may have expired by now (15-min TTL, 30-min
    sessions); what is re-checked is the account, for desktop tokens the
    device's revocation, and otherwise the session version captured at the
    upgrade.
    """
    from app.core import db as core_db
    from app.services.desktop_auth.desktop_auth_service import (
        DesktopAuthError,
        DesktopAuthService,
    )

    with core_db.create_session() as db:
        user = db.get(User, principal.user_id)
        if user is None or not user.is_active or not AccessPolicyService.is_account_valid(user):
            return False
        if principal.client_kind == "desktop":
            try:
                DesktopAuthService.verify_active_or_raise(db, principal.external_client_id)
            except DesktopAuthError:
                return False
        elif (
            principal.session_version is not None
            and user.session_version != principal.session_version
        ):
            return False
    return True


# ── External client attribution ────────────────────────────────────────


def get_current_client_claims(token: TokenDep) -> tuple[str | None, str | None]:
    """Extract ``(client_kind, external_client_id)`` from the bearer JWT.

    Desktop-issued access tokens include these extra claims.  Ordinary web-session
    JWTs will not carry them, so both values default to ``None`` gracefully.

    This dependency piggybacks on the same token that ``CurrentUser`` has already
    validated — it does a second decode only to read the extra claims, and treats
    any decode failure as a non-fatal absence of those claims.

    Returns:
        ``(client_kind, external_client_id)`` — either may be ``None``.
    """
    payload = security.decode_token_claims(token)
    if payload is None:
        return None, None
    client_kind = payload.get("client_kind") or None
    external_client_id = payload.get("external_client_id") or None
    return client_kind, external_client_id


CurrentClientClaims = Annotated[
    tuple[str | None, str | None], Depends(get_current_client_claims)
]


def get_current_token_claims(token: TokenDep) -> dict[str, Any]:
    """The bearer JWT's full claim dict (``{}`` if it cannot be decoded).

    Pair with ``CurrentUser`` (which validates the token): used to find the
    caller's own session — ``sid`` for a web session, ``external_client_id``
    for a desktop token — e.g. to keep it when ending the others.
    """
    return security.decode_token_claims(token) or {}


CurrentTokenClaims = Annotated[dict[str, Any], Depends(get_current_token_claims)]


# ── Credential-minting gate for CLI-exchanged desktop sessions ─────────


def ensure_not_cli_exchanged_session(
    db: Session,
    external_client_id: str | None,
) -> None:
    """Refuse a desktop session that was bought with a CLI account token.

    ``POST /cli/account/desktop-token`` converts an account CLI token into an
    ordinary user JWT. Without this gate that session can walk back to the
    platform's credential-minting surfaces and produce a **fresh** account CLI
    token — one carrying no provenance link to the original, and therefore
    outliving the revoke cascade. A user who revoked the leaked ``account.json``
    would have ended nothing.

    Apply it to every route matching that property, stated no wider than the
    paragraph above: *surfaces that mint a credential of a class the
    account-token revoke cascade is built to reach — an account CLI token, a
    per-agent CLI token, or a native desktop/mobile session — through a path
    that records no ``minted_by_account_token_id`` link to the account token.*
    ``AccountCLIService.revoke_account_token`` is the authority on which classes
    those are. Stated as "any token outliving the cascade" the property
    over-selects: it takes in agent-API external keys and A2A access tokens,
    which are listed and revocable through their own routes and are excluded by
    decision. Do not apply it by route list learned from a document — re-derive
    the set against the property, because a new minting route added later
    inherits the loop silently.

    Known residue *outside* the property, recorded so nobody rediscovers it as a
    gap in this gate: the MCP OAuth consent (``routes/mcp_consent.py``) is
    reachable from the exchanged session and mints a credential that outlives
    the cascade and has no owner-reachable revocation. That is a revocation gap
    on the MCP side, tracked separately; it is not a member of this set.

    Deliberately **not** applied to revocation or read routes: a compromised
    session must never be able to stop its victim from revoking things, and
    withholding a listing buys nothing.

    **The property is action-granular, so the application must be too.** Where a
    route carries the action in its *body* rather than in its path — the consent
    endpoints, whose ``action`` is ``"approve"`` or ``"deny"`` — a route-level
    ``dependency`` refuses both halves, and the half that mints nothing is the
    safety action. That is the same class of mistake this paragraph's neighbour
    identifies for revocation routes, though weaker in consequence: a blocked
    revoke leaves a live credential live, while a blocked deny only leaves the
    pending request to expire, and the user can still refuse it from a browser
    session. Such a route calls this function *inside the handler*, on the
    minting branch (see ``routes/desktop_auth.py::consent`` and
    ``routes/app_auth.py``); the ``NoCliExchangedSession`` dependency is for
    routes that mint unconditionally. Where the two actions are already two
    routes — ``/cli/account/login/approve`` versus ``/cli/account/login/reject``
    — the route list already expresses that, and only the approving one is gated.

    **The in-handler branch is written as "not the non-minting action", never as
    "the minting action".** ``DesktopAuthService.process_consent`` treats
    anything that is not ``"deny"`` as an approval, so a gate keyed on
    ``== "approve"`` matches it only because the handler rejects every other
    value with a 400 first — three places that must agree where the route
    ``dependency`` needed no agreement at all. Keyed on ``!= "deny"`` the gate
    fails closed instead: a third action added later is gated by default rather
    than silently reopening the loop.

    Scoped by provenance, not by client kind — a desktop session created by a
    human browser consent is unaffected, including one on a client that was
    CLI-exchanged earlier and has since been re-consented.

    **This is the plain function, and the in-handler callers must use it rather
    than the dependency below.** Calling a FastAPI dependency directly happens to
    work today only because it takes no injected defaults and is ``def`` rather
    than ``async def``; making it ``async`` later, or giving it a parameter with a
    ``= Depends(...)`` default, would turn every in-handler call into a silent
    no-op — the gate would stop firing with no error, while the route-``dependency``
    call sites kept working. Splitting the check out of the injection removes that
    failure mode structurally instead of asking the next editor to remember it.

    Raises:
        HTTPException: 403 when the caller is a live CLI-exchanged session.
    """
    from app.services.desktop_auth.desktop_auth_service import DesktopAuthService

    if DesktopAuthService.is_cli_exchanged_session(db, external_client_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            # Names the property, not one route's flavour of it. The gated set
            # spans the two CLI setup-token routes and device-login approval,
            # which do mint a CLI credential, *and* consent approval, which
            # mints a native desktop/mobile session instead — so a message
            # naming CLI-credential creation misdescribes the last of them.
            detail=(
                "This desktop session was linked from a CLI account token and "
                "cannot grant new credentials or approve new sign-ins. Sign in "
                "through the browser to do this."
            ),
        )


def forbid_cli_exchanged_desktop_session(
    claims: CurrentClientClaims,
    db: SessionDep,
) -> None:
    """Injection adapter over ``ensure_not_cli_exchanged_session``.

    Holds no logic of its own so the two forms can never disagree. Use it as a
    route ``dependency`` (via ``NoCliExchangedSession``) on routes that mint
    unconditionally; a route whose minting depends on a body field calls
    ``ensure_not_cli_exchanged_session`` directly on the minting branch.
    """
    _client_kind, external_client_id = claims
    ensure_not_cli_exchanged_session(db, external_client_id)


NoCliExchangedSession = Depends(forbid_cli_exchanged_desktop_session)
