import sentry_sdk
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.middleware.cors import CORSMiddleware

from app.acp.server import router as acp_router, acp_runtime
from app.api.main import api_router
from app.api.routes.agent_hooks import router as agent_hooks_router
from app.api.routes.git_http import router as git_http_router
from app.api.routes.artifact_content import router as artifact_content_router
from app.api.routes.dashboard_frame_content import router as dashboard_frame_content_router
from app.core.access_log_filter import install_access_log_filter
from app.core.artifact_content_middleware import ArtifactContentMiddleware
from app.core.artifact_upload_limit_middleware import ArtifactUploadLimitMiddleware
from app.core.robots_middleware import RobotsTagMiddleware
from app.core.security_headers_middleware import SecurityHeadersMiddleware
from app.api.routes.cli import setup_router as cli_setup_router
from app.api.routes.desktop_auth import router as desktop_auth_router  # noqa: F401 (used below)
from app.api.routes.local_agent_kit import start_router as local_agent_kit_router
from app.mcp.oauth_routes import router as mcp_oauth_router, wellknown_router as mcp_wellknown_router
from app.mcp.upload_routes import router as mcp_upload_router
from app.mcp.server import mcp_registry
from app.core.config import settings

# Configure logging
# Note: basicConfig is a no-op when uvicorn already configured root logger,
# so we also attach a handler to the "app" logger explicitly below.
logging.basicConfig(
    level=logging.DEBUG if settings.ENVIRONMENT == "local" else logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Ensure all app.* loggers can emit to console even when uvicorn owns root.
_app_logger = logging.getLogger("app")
if not _app_logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
    _app_logger.addHandler(_handler)
_app_logger.setLevel(logging.DEBUG if settings.ENVIRONMENT == "local" else logging.INFO)

# Set DEBUG level for specific modules we want to debug
if settings.ENVIRONMENT == "local":
    logging.getLogger("app.services.environments.adapters.docker_adapter").setLevel(logging.DEBUG)
    logging.getLogger("app.services.environments.environment_lifecycle").setLevel(logging.DEBUG)


def custom_generate_unique_id(route: APIRoute) -> str:
    return f"{route.tags[0]}-{route.name}"


if settings.SENTRY_DSN and settings.ENVIRONMENT != "local":
    # Content URLs (/a/, /d/) carry a capability and page data: never sent.
    from app.core.access_log_filter import sentry_before_send, sentry_before_send_transaction

    sentry_sdk.init(
        dsn=str(settings.SENTRY_DSN),
        enable_tracing=True,
        before_send=sentry_before_send,
        before_send_transaction=sentry_before_send_transaction,
    )


# ── Desktop app instance discovery endpoint ────────────────────────────────
# Registered at root level (not under /api/v1) per RFC 8615 /.well-known/
from fastapi import APIRouter as _APIRouter

from app.api.deps import SessionDep
from app.services.brand_theme.brand_theme_service import BrandThemeService
from app.services.brand_theme.schema import SCHEMA_MAJOR as BRAND_THEME_SCHEMA_MAJOR
from sqlmodel import Session as _DbSession

from app.services.voice_transcription.config_service import VoiceTranscriptionConfigService


def _voice_transcription_discovery(session: _DbSession) -> dict | None:
    """The ``voice_transcription`` discovery block, or ``None``.

    Present only while the relay is on with a usable provider; absent means a
    client hides the "Cinna server" option. Never worth failing discovery
    for, so a lookup error is logged, rolled back and treated as absent (the
    same wrapping as the brand theme block).
    """
    try:
        return VoiceTranscriptionConfigService.discovery_block(session)
    except Exception:
        logger.exception("Voice transcription lookup failed; omitting it from discovery")
        session.rollback()
        return None

_desktop_wellknown_router = _APIRouter(tags=["desktop-auth"])


@_desktop_wellknown_router.get("/.well-known/cinna-desktop")
def cinna_desktop_discovery(session: SessionDep) -> dict:
    """Return instance metadata for Cinna Desktop app discovery.

    Endpoint field names follow RFC 8414 (OAuth 2.0 Authorization Server
    Metadata): ``authorization_endpoint``, ``token_endpoint``,
    ``userinfo_endpoint``.
    """
    # Backend origin: these are API endpoints a native client calls
    # directly (token, userinfo) or sends a browser to (authorize).
    # On a split-host deployment the SPA origin has no /api/v1.
    base = f"{settings.backend_base_url}{settings.API_V1_STR}/desktop-auth"
    payload = {
        "instance_name": settings.PROJECT_NAME,
        "authorization_endpoint": f"{base}/authorize",
        "token_endpoint": f"{base}/token",
        "userinfo_endpoint": f"{base}/userinfo",
        "version": "1.0",
        "desktop_auth_enabled": settings.DESKTOP_AUTH_ENABLED,
        # Artifacts API version (D13); absent on cores without the feature.
        "artifacts": 1,
        # Agent Details API version (GET .../details); a client shows the
        # Details button only when this flag is present.
        "agent_details": 1,
        # User messages API version; a client hides its messages tools and UI
        # when this flag is absent. 2 = drafts (cloud agents and the CLI
        # prepare, the user approves), open with agent / make a task, origin.
        "messages": 2,
        # Canonical web origin, taken from FRONTEND_HOST (may differ from the
        # backend origin above). A share link copied from another origin that
        # serves the same SPA (alias domain, misconfigured/default
        # FRONTEND_HOST) will not match: treat it as an unknown server, not an error.
        "web_origin": settings.FRONTEND_HOST.rstrip("/"),
    }

    # Optional local-development block. Absent => this instance does not offer
    # desktop clients the cinna-cli account-workspace bootstrap; a desktop that
    # does not understand the block ignores it, so adding it is backward
    # compatible. The setup-token endpoint is the EXISTING mint route the
    # Settings card already calls — the desktop is just another CurrentUser
    # caller against it. Backend origin again: the SPA origin has no /api/v1.
    if settings.DESKTOP_AUTH_ENABLED and settings.DESKTOP_LOCAL_DEV_ENABLED:
        payload["local_dev"] = {
            "setup_token_endpoint": (
                f"{settings.backend_base_url}{settings.API_V1_STR}"
                f"/cli/account/setup-tokens"
            ),
            "cinna_cli_version": settings.CINNA_CLI_VERSION,
            # Same value /cli/agents/{id}/sync-runtime returns, from the same
            # setting, so the two can never diverge.
            "mutagen_version": settings.MUTAGEN_VERSION,
        }

    # Brand theme (README B8): present only while a theme is published. It
    # advertises the schema major version, never the revision — a desktop
    # caches discovery for its whole session, so freshness comes from the
    # theme endpoint's ETag. Backend origin, like the endpoints above.
    # Optional and never worth failing discovery for: the auth endpoints
    # above must survive a brand-theme query error.
    try:
        has_brand_theme = BrandThemeService.published(session) is not None
    except Exception:
        logger.exception("Brand theme lookup failed; omitting it from discovery")
        session.rollback()
        has_brand_theme = False
    if has_brand_theme:
        payload["brand_theme"] = {
            "schema": BRAND_THEME_SCHEMA_MAJOR,
            "url": f"{settings.backend_base_url}{settings.API_V1_STR}/brand-theme",
        }

    voice_transcription = _voice_transcription_discovery(session)
    if voice_transcription is not None:
        payload["voice_transcription"] = voice_transcription

    return payload


_app_wellknown_router = _APIRouter(tags=["app-auth"])


@_app_wellknown_router.get("/.well-known/cinna-app")
def cinna_app_discovery(session: SessionDep) -> dict:
    """Return instance metadata for Cinna Mobile app discovery.

    Mirrors /.well-known/cinna-desktop but points at the parallel /app-auth
    surface. Endpoint field names follow RFC 8414 (OAuth 2.0 Authorization
    Server Metadata): ``authorization_endpoint``, ``token_endpoint``,
    ``userinfo_endpoint``.
    """
    # Backend origin: these are API endpoints a native client calls
    # directly (token, userinfo) or sends a browser to (authorize).
    # On a split-host deployment the SPA origin has no /api/v1.
    base = f"{settings.backend_base_url}{settings.API_V1_STR}/app-auth"
    payload = {
        "instance_name": settings.PROJECT_NAME,
        "authorization_endpoint": f"{base}/authorize",
        "token_endpoint": f"{base}/token",
        "userinfo_endpoint": f"{base}/userinfo",
        "version": "1.0",
        "app_auth_enabled": settings.APP_AUTH_ENABLED,
        "agent_details": 1,
    }
    voice_transcription = _voice_transcription_discovery(session)
    if voice_transcription is not None:
        payload["voice_transcription"] = voice_transcription
    return payload


# Startup and shutdown imports
from app.services.events.event_service import event_service
from app.services.files.file_cleanup_scheduler import (
    start_scheduler as start_file_cleanup_scheduler,
    shutdown_scheduler as shutdown_file_cleanup_scheduler
)
from app.services.environments.environment_suspension_scheduler import (
    start_scheduler as start_suspension_scheduler,
    shutdown_scheduler as shutdown_suspension_scheduler
)
from app.services.environments.bundle_auto_update_scheduler import (
    start_scheduler as start_bundle_auto_update_scheduler,
    shutdown_scheduler as shutdown_bundle_auto_update_scheduler,
)
from app.services.tasks.task_trigger_scheduler import (
    start_scheduler as start_task_trigger_scheduler,
    shutdown_scheduler as shutdown_task_trigger_scheduler
)
from app.services.messages.user_message_draft_scheduler import (
    start_scheduler as start_message_draft_scheduler,
    shutdown_scheduler as shutdown_message_draft_scheduler,
)
from app.services.agents.agent_schedule_scheduler import (
    start_scheduler as start_agent_schedule_scheduler,
    shutdown_scheduler as shutdown_agent_schedule_scheduler
)
from app.services.email.sending_scheduler import (
    start_scheduler as start_email_sending_scheduler,
    shutdown_scheduler as shutdown_email_sending_scheduler
)
from app.services.server_channels.channel_pending_scheduler import (
    start_scheduler as start_channel_pending_scheduler,
    shutdown_scheduler as shutdown_channel_pending_scheduler
)
from app.services.server_channels.channel_poll_scheduler import (
    start_scheduler as start_channel_poll_scheduler,
    shutdown_scheduler as shutdown_channel_poll_scheduler
)
from app.services.environments.environment_status_scheduler import (
    start_scheduler as start_env_status_scheduler,
    shutdown_scheduler as shutdown_env_status_scheduler
)
from app.services.cli.cli_setup_token_scheduler import (
    start_scheduler as start_cli_cleanup_scheduler,
    shutdown_scheduler as shutdown_cli_cleanup_scheduler
)
from app.services.cli.device_login_scheduler import (
    start_scheduler as start_device_login_cleanup_scheduler,
    shutdown_scheduler as shutdown_device_login_cleanup_scheduler
)
from app.services.desktop_auth.desktop_auth_scheduler import (
    start_scheduler as start_desktop_auth_cleanup_scheduler,
    shutdown_scheduler as shutdown_desktop_auth_cleanup_scheduler
)
from app.services.users.web_session_scheduler import (
    start_scheduler as start_web_session_cleanup_scheduler,
    shutdown_scheduler as shutdown_web_session_cleanup_scheduler,
)
from app.services.bundles.app_data_orphan_scheduler import (
    start_scheduler as start_app_data_orphan_scheduler,
    shutdown_scheduler as shutdown_app_data_orphan_scheduler,
)
from app.services.bundles.app_data_gc_scheduler import (
    start_scheduler as start_app_data_gc_scheduler,
    shutdown_scheduler as shutdown_app_data_gc_scheduler,
)
from app.services.users.mfa_cleanup_service import (
    start_scheduler as start_mfa_cleanup_scheduler,
    shutdown_scheduler as shutdown_mfa_cleanup_scheduler,
)
from app.services.credentials.model_discovery_scheduler import (
    start_scheduler as start_model_discovery_scheduler,
    shutdown_scheduler as shutdown_model_discovery_scheduler,
)
from app.services.credentials.oauth_refresh_scheduler import (
    start_scheduler as start_oauth_refresh_scheduler,
    shutdown_scheduler as shutdown_oauth_refresh_scheduler,
)
from app.services.credentials.key_provisioning_scheduler import (
    start_scheduler as start_key_provisioning_scheduler,
    shutdown_scheduler as shutdown_key_provisioning_scheduler,
)
from app.services.routing.routing_trace_scheduler import (
    start_scheduler as start_routing_trace_scheduler,
    shutdown_scheduler as shutdown_routing_trace_scheduler,
)
from app.services.environments.env_audit.retention_scheduler import (
    start_scheduler as start_env_audit_retention_scheduler,
    shutdown_scheduler as shutdown_env_audit_retention_scheduler,
)
from app.services.plugins.plugin_snapshot_worker import (
    start_scheduler as start_plugin_snapshot_worker,
    shutdown_scheduler as shutdown_plugin_snapshot_worker,
)
from app.services.system.status_repair_scheduler import (
    start_scheduler as start_status_repair_scheduler,
    shutdown_scheduler as shutdown_status_repair_scheduler,
)
from app.services.notifications.notification_digest_scheduler import (
    start_scheduler as start_notification_digest_scheduler,
    shutdown_scheduler as shutdown_notification_digest_scheduler,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application startup and shutdown."""
    # --- Startup ---
    # Dashboard frame URLs (/d/…) carry a capability and page data: never log them.
    install_access_log_filter()
    # Desktop agents (git): a missing / non-executable pre-receive hook means every
    # share is refused (503); say so loudly at boot rather than on first push.
    from app.services.library.git_http_service import GitHttpService

    GitHttpService.log_hook_status()
    # Background schedulers run real APScheduler BackgroundSchedulers whose jobs
    # bind to the application DB engine. The pytest harness sets
    # ``settings.TESTING`` so they never start under test (an isolation escape:
    # a job firing mid-run would mutate the dev DB from inside a test). In
    # production ``TESTING`` is False, so every scheduler starts as before.
    if not settings.TESTING:
        # First: a scheduler could use an environment that never got its workspace.
        from app.services.environments.workspace_switch import (
            recover_interrupted_switches,
        )

        recover_interrupted_switches()
        start_file_cleanup_scheduler()
        start_suspension_scheduler()
        start_bundle_auto_update_scheduler()
        start_task_trigger_scheduler()
        start_message_draft_scheduler()
        start_agent_schedule_scheduler()
        start_email_sending_scheduler()
        start_channel_pending_scheduler()
        start_channel_poll_scheduler()
        start_env_status_scheduler()
        start_cli_cleanup_scheduler()
        start_device_login_cleanup_scheduler()
        start_desktop_auth_cleanup_scheduler()
        start_web_session_cleanup_scheduler()
        start_app_data_orphan_scheduler()
        start_app_data_gc_scheduler()
        start_mfa_cleanup_scheduler()
        start_model_discovery_scheduler()
        start_key_provisioning_scheduler()
        start_oauth_refresh_scheduler()
        start_routing_trace_scheduler()
        start_env_audit_retention_scheduler()
        start_status_repair_scheduler()
        start_notification_digest_scheduler()
        start_plugin_snapshot_worker()

    # Register backend event handlers
    from app.models.events.event import EventType
    from app.services.environments.environment_service import EnvironmentService
    from app.services.events.activity_service import ActivityService
    from app.services.sessions.session_service import SessionService

    # --- Synced Workspace File Registry-driven event wiring ---
    #
    # All auto-synced workspace files are declared once in
    # ``app.services.environments.synced_files.SYNCED_FILES``. We derive the
    # handler registrations from that registry so adding a synced file is a
    # one-line change there (no hand-editing several blocks here):
    #   - bidirectional entries  → EnvironmentService reconcile handlers
    #   - pull_only entries       → their cache-refresh post-action handler
    from app.services.environments.synced_files import (
        bidirectional_files,
        pull_only_files,
    )
    from app.services.agents.agent_skills_service import AgentSkillsService
    from app.services.agents.agent_status_service import AgentStatusService
    from app.services.agents.cli_commands_service import CLICommandsService
    from app.services.agents.agent_details.cache import AgentDetailsCacheService

    # Bidirectional prompt files: reconcile after a building session completes
    # (STREAM_COMPLETED) and after a watched-file change (WORKSPACE_FILES_CHANGED,
    # e.g. a Mutagen sync from the CLI). Both reconcile handlers are env⇄DB.
    if bidirectional_files():
        event_service.register_handler(
            event_type=EventType.STREAM_COMPLETED,
            handler=EnvironmentService.handle_stream_completed_event,
        )
        event_service.register_handler(
            event_type=EventType.WORKSPACE_FILES_CHANGED,
            handler=EnvironmentService.handle_workspace_files_changed_event,
        )

    # Pull-only env-authoritative caches: refresh after every backend-triggered
    # action that touched the agent-env. The full post-action event set now
    # INCLUDES ``ENVIRONMENT_ACTIVATED`` for every pull-only file — this closes
    # Gap 1 (STATUS.md was previously not pulled on activation; CLI commands
    # already was). Per-env rate limiting inside refresh_after_action dedupes
    # bursts. Each event carries ``environment_id`` in meta.
    # ``STREAM_INTERRUPTED`` is emitted *instead of* STREAM_COMPLETED for a
    # stopped turn, which may still have written files before the stop.
    _POST_ACTION_EVENTS = (
        EventType.ENVIRONMENT_ACTIVATED,
        EventType.STREAM_COMPLETED,
        EventType.STREAM_ERROR,
        EventType.STREAM_INTERRUPTED,
        EventType.CRON_COMPLETED_OK,
        EventType.CRON_TRIGGER_SESSION,
        EventType.CRON_ERROR,
        EventType.WORKSPACE_FILES_CHANGED,
    )
    _PULL_ONLY_HANDLERS = {
        "status": AgentStatusService.handle_post_action_event,
        "cli_commands": CLICommandsService.handle_post_action_event,
        "skills": AgentSkillsService.handle_post_action_event,
        # Both reserved Details paths feed one cache, so they share a handler.
        "agent_details_html": AgentDetailsCacheService.handle_post_action_event,
        "agent_details_md": AgentDetailsCacheService.handle_post_action_event,
    }
    # Register each distinct handler once per event: two registry entries
    # sharing a handler must not fetch twice for one event.
    _registered_handlers: set = set()
    for synced_file in pull_only_files():
        handler = _PULL_ONLY_HANDLERS.get(synced_file.key)
        if handler is None:
            logger.warning(
                "No post-action handler registered for pull-only synced file %r",
                synced_file.key,
            )
            continue
        if handler in _registered_handlers:
            continue
        _registered_handlers.add(handler)
        for _event_type in _POST_ACTION_EVENTS:
            event_service.register_handler(
                event_type=_event_type,
                handler=handler,
            )

    # Agent REST API: re-harvest the producer spec once an env is running
    # (start / activate / rebuild / status repair all emit ENVIRONMENT_ACTIVATED).
    from app.services.agent_api.agent_api_service import AgentApiService

    event_service.register_handler(
        event_type=EventType.ENVIRONMENT_ACTIVATED,
        handler=AgentApiService.handle_environment_activated,
    )

    # Activity service handlers for streaming lifecycle
    event_service.register_handler(
        event_type=EventType.STREAM_STARTED,
        handler=ActivityService.handle_stream_started
    )
    event_service.register_handler(
        event_type=EventType.STREAM_COMPLETED,
        handler=ActivityService.handle_stream_completed
    )
    event_service.register_handler(
        event_type=EventType.STREAM_ERROR,
        handler=ActivityService.handle_stream_error
    )
    event_service.register_handler(
        event_type=EventType.STREAM_INTERRUPTED,
        handler=ActivityService.handle_stream_interrupted
    )

    # Session service handlers for session status management
    event_service.register_handler(
        event_type=EventType.STREAM_STARTED,
        handler=SessionService.handle_stream_started
    )
    event_service.register_handler(
        event_type=EventType.STREAM_COMPLETED,
        handler=SessionService.handle_stream_completed
    )
    event_service.register_handler(
        event_type=EventType.STREAM_ERROR,
        handler=SessionService.handle_stream_error
    )
    event_service.register_handler(
        event_type=EventType.STREAM_INTERRUPTED,
        handler=SessionService.handle_stream_interrupted
    )
    # Capability proposals: installs queued behind a session's stream start
    # once that stream ends (any of the three end events).
    from app.services.addons.capability_proposal_service import (
        CapabilityProposalService,
    )

    for _event_type in (
        EventType.STREAM_COMPLETED,
        EventType.STREAM_ERROR,
        EventType.STREAM_INTERRUPTED,
    ):
        event_service.register_handler(
            event_type=_event_type,
            handler=CapabilityProposalService.handle_stream_ended,
        )

    # Session service handler for processing pending messages when environment activates
    event_service.register_handler(
        event_type=EventType.ENVIRONMENT_ACTIVATED,
        handler=SessionService.handle_environment_activated
    )

    # Input task service handlers for task status sync from sessions
    from app.services.tasks.input_task_service import InputTaskService

    event_service.register_handler(
        event_type=EventType.STREAM_STARTED,
        handler=InputTaskService.handle_stream_started
    )
    event_service.register_handler(
        event_type=EventType.STREAM_COMPLETED,
        handler=InputTaskService.handle_stream_completed
    )
    event_service.register_handler(
        event_type=EventType.STREAM_ERROR,
        handler=InputTaskService.handle_stream_error
    )
    # To-do progress tracking: propagate session to-do updates to tasks
    event_service.register_handler(
        event_type=EventType.TODO_LIST_UPDATED,
        handler=InputTaskService.handle_todo_list_updated
    )

    # Task lifecycle activity handler
    event_service.register_handler(
        event_type=EventType.TASK_STATUS_UPDATED,
        handler=ActivityService.handle_task_status_changed
    )

    # Session state handlers: activity creation + task feedback delivery
    event_service.register_handler(
        event_type=EventType.SESSION_STATE_UPDATED,
        handler=ActivityService.handle_session_state_updated
    )
    event_service.register_handler(
        event_type=EventType.SESSION_STATE_UPDATED,
        handler=InputTaskService.handle_session_state_updated
    )

    # Server channels: deliver the agent's reply back out through the channel
    # the message arrived on. They fire for every stream on the instance and
    # gate on `session.integration_type.startswith("channel_")` — after a
    # dict lookup in the streaming relay's registry, which has to come first
    # so a channel turn's tail is taken outside the DB session (see
    # `ChannelOutboundService._take_stream_tail`), and which answers "no
    # relay" for every non-channel session at the cost of one dict miss.
    #
    # STREAM_INTERRUPTED is emitted *instead of* STREAM_COMPLETED when a turn
    # is stopped, so without the third subscription an interrupted channel turn
    # leaves its status notice stranded on "working on your message…" until the
    # next turn patches it.
    from app.services.server_channels.channel_outbound_service import (
        ChannelOutboundService,
    )

    event_service.register_handler(
        event_type=EventType.STREAM_COMPLETED,
        handler=ChannelOutboundService.handle_stream_completed
    )
    event_service.register_handler(
        event_type=EventType.STREAM_ERROR,
        handler=ChannelOutboundService.handle_stream_error
    )
    event_service.register_handler(
        event_type=EventType.STREAM_INTERRUPTED,
        handler=ChannelOutboundService.handle_stream_interrupted
    )

    logger.info("Registered backend event handlers (EnvironmentService, ActivityService, SessionService, InputTaskService, ChannelOutboundService)")

    # Retired access-policy env settings: still honoured as the first-boot
    # seed, never as a live value. Warn so an operator who edits .env and
    # restarts is told where the setting actually lives now.
    from app.services.users.access_policy_service import AccessPolicyService

    AccessPolicyService.warn_if_env_overrides_present()

    # Availability check for the platform email sender.
    if not settings.emails_enabled:
        logger.warning(
            "Email sending disabled: SMTP_HOST / EMAILS_FROM_EMAIL not set. "
            "Password reset and system notifications will be skipped."
        )

    logger.info("Application startup complete")

    # MCP registry manages per-connector session manager lifecycles.
    # Its run() context creates a parent anyio task group; each connector's
    # session_manager.run() is started within it on first request.
    async with mcp_registry.run():
        try:
            yield
        finally:
            await acp_runtime.shutdown()

    # --- Shutdown ---
    if not settings.TESTING:
        shutdown_file_cleanup_scheduler()
        shutdown_suspension_scheduler()
        shutdown_bundle_auto_update_scheduler()
        shutdown_task_trigger_scheduler()
        shutdown_message_draft_scheduler()
        shutdown_agent_schedule_scheduler()
        shutdown_email_sending_scheduler()
        shutdown_channel_pending_scheduler()
        shutdown_channel_poll_scheduler()
        shutdown_env_status_scheduler()
        shutdown_cli_cleanup_scheduler()
        shutdown_device_login_cleanup_scheduler()
        shutdown_desktop_auth_cleanup_scheduler()
        shutdown_web_session_cleanup_scheduler()
        shutdown_app_data_orphan_scheduler()
        shutdown_app_data_gc_scheduler()
        shutdown_mfa_cleanup_scheduler()
        shutdown_model_discovery_scheduler()
        shutdown_key_provisioning_scheduler()
        shutdown_oauth_refresh_scheduler()
        shutdown_routing_trace_scheduler()
        shutdown_env_audit_retention_scheduler()
        shutdown_status_repair_scheduler()
        shutdown_notification_digest_scheduler()
        shutdown_plugin_snapshot_worker()
    event_service.shutdown()
    logger.info("Application shutdown complete")


app = FastAPI(
    title=settings.PROJECT_NAME,
    openapi_url=f"{settings.API_V1_STR}/openapi.json",
    generate_unique_id_function=custom_generate_unique_id,
    lifespan=lifespan,
)

# CORS: MCP OAuth and protocol endpoints are accessed by external MCP clients
# whose origins aren't known ahead of time. Using allow_origin_regex to reflect
# any incoming Origin (CORSMiddleware reflects the actual value, not "*", so it
# works with allow_credentials). The regex is unconditional — MCP requires it in
# both local dev and production. API endpoints remain protected by JWT auth.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.all_cors_origins,
    allow_origin_regex=r".*",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # This middleware *replaces* any Access-Control-Expose-Headers a route set
    # for itself, so a header a cross-origin caller must read has to be listed
    # here. X-Kit-Version is how a browser-hosted assistant checks whether its
    # copy of the Local Agent Kit is current without re-downloading it.
    # Retry-After is not CORS-safelisted; the SPA reads it on the login 429.
    expose_headers=[
        "mcp-session-id",
        "mcp-protocol-version",
        "X-Kit-Version",
        "Retry-After",
    ],
)

# Artifact content (/a/) — MUST stay registered after CORSMiddleware so it is
# the outer layer: it answers /a/ preflights itself and rewrites the CORS
# headers CORSMiddleware adds (reflected origin + credentials) to a bare
# ``Access-Control-Allow-Origin: *``, and stamps the security headers on every
# /a/ response, errors included. See app/core/artifact_content_middleware.py.
app.add_middleware(ArtifactContentMiddleware)
# Body cap for artifact uploads, whatever the reverse proxy allows.
app.add_middleware(ArtifactUploadLimitMiddleware)
# nosniff / Referrer-Policy / HSTS, set only where absent (never XFO or CSP:
# the SPA iframes backend content). See app/core/security_headers_middleware.py.
app.add_middleware(SecurityHeadersMiddleware)
# X-Robots-Tag noindex on every HTTP response — MUST stay the last
# add_middleware call so it is the outermost layer and also stamps the
# responses the middlewares above write themselves (/a/ preflights and 500s,
# upload 413s) and the mounted sub-apps. See app/core/robots_middleware.py.
app.add_middleware(RobotsTagMiddleware)

app.include_router(api_router, prefix=settings.API_V1_STR)

# Public agent webhook execution endpoint — no /api/v1 prefix, no JWT auth.
# Authenticated via encrypted bearer token inside the service layer.
app.include_router(agent_hooks_router, prefix="/agent-hooks")

# Desktop agents' git smart HTTP (/git/<repo_id>.git/...) — no /api/v1 prefix, not
# in the OpenAPI schema; token auth in the route (Bearer or Basic password).
app.include_router(git_http_router)

# Artifact content (/a/v/<cap>/<path>, /a/z/<cap>) — no /api/v1 prefix, not in the
# OpenAPI schema; the view capability in the path is the credential.
app.include_router(artifact_content_router)

# Dashboard component frames (/d/v/<cap>/<path>) — no /api/v1 prefix, not in the
# OpenAPI schema; the frame capability in the path is the credential. Shares
# ArtifactContentMiddleware (CORS, error headers) with /a/.
app.include_router(dashboard_frame_content_router)

# CLI setup bootstrap endpoint (top-level, short URL for curl oneliner)
app.include_router(cli_setup_router)

# Desktop app instance discovery (RFC 8615 /.well-known/ path, no /api/v1 prefix)
app.include_router(_desktop_wellknown_router)
# Mobile app instance discovery (parallel /app-auth surface)
app.include_router(_app_wellknown_router)

# Local Agent Kit — public, unauthenticated /agent-start surface. Mounted twice on
# purpose: /agent-start is the canonical pasteable URL (needs its own reverse-proxy
# block, since it sits at the origin root next to the SPA), and /api/agent-start is
# the alias every deployment already proxies via the universal /api/ rule.
# All kit-internal links use the alias, so an un-updated proxy still works.
app.include_router(local_agent_kit_router, prefix="/agent-start")
app.include_router(local_agent_kit_router, prefix="/api/agent-start")

# RFC 9728 Protected Resource Metadata (must be at root level)
app.include_router(mcp_wellknown_router)

# MCP OAuth routes (must be before any /mcp mount)
app.include_router(mcp_oauth_router, prefix="/mcp/oauth")

# MCP file upload route (must be before /mcp ASGI mount — FastAPI routes match first)
app.include_router(mcp_upload_router)

# Per-connector MCP server mount (must be after /mcp/oauth routes)
app.include_router(acp_router)
app.mount("/mcp", mcp_registry)

# Mount the Socket.IO ASGI app at /ws
socket_app = event_service.get_asgi_app()
app.mount("/ws", socket_app)
