import os
import re
import logging
import json
import asyncio
import hmac
import mimetypes
import subprocess
import threading
import anyio
from contextlib import contextmanager
from email.utils import formatdate
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, WebSocket, status, File, UploadFile, Form
from fastapi.responses import StreamingResponse, Response, FileResponse
from datetime import datetime
from typing import Annotated, Any, AsyncIterator, Iterator
from pathlib import Path

try:
    import httpx as _httpx  # available in env container
    _HTTPX_AVAILABLE = True
except ImportError:
    _HTTPX_AVAILABLE = False

from pydantic import BaseModel as _BaseModel
from starlette.requests import ClientDisconnect

from ..agent_token import current_agent_token, export_to_environ, token_required
from .models import (
    HealthCheckResponse,
    ChatRequest,
    ChatResponse,
    AgentPromptsResponse,
    AgentPromptsUpdate,
    AgentHandoverUpdate,
    AgentHandoverResponse,
    CredentialsUpdate,
    WorkspaceTreeResponse,
    FileUploadResponse,
    DatabaseTableEntry,
    SQLiteDatabaseSchema,
    SQLiteQueryRequest,
    SQLiteQueryResult,
    PluginManifest,
    PluginsInstallResponse,
    PluginsSettingsResponse,
    McpServerManifest,
    McpServersResponse,
    SkillsIndexResponse,
    CommandStreamRequest,
)
from .sdk_manager import sdk_manager
from . import (
    github_access,
    plugin_mcp,
    repos_file,
    runtime_manifest,
    workspace_access,
)
from .agent_env_service import AgentEnvService
from .active_session_manager import active_session_manager
from .prompt_generator import PromptGenerator
from .tools.cinna_tasks_protocol import PROTOCOL_VERSION as TASK_PROTOCOL_VERSION
from .endpoint_runner import DEFAULT_TIMEOUT_S, MAX_STDOUT_BYTES, clamp_timeout, run_script

router = APIRouter(tags=["agent"])
logger = logging.getLogger(__name__)

# Import CredentialGuard singleton (Phase 2 — output redaction)
try:
    from .security.credential_guard import credential_guard as _credential_guard
    _CREDENTIAL_GUARD_AVAILABLE = True
except ImportError:
    _credential_guard = None  # type: ignore[assignment]
    _CREDENTIAL_GUARD_AVAILABLE = False


# ── Security proxy models ─────────────────────────────────────────────────────

class _SecurityEventReport(_BaseModel):
    """Payload for the security event proxy endpoint."""
    event_type: str
    tool_name: str | None = None
    tool_input: str | None = None
    session_id: str | None = None
    environment_id: str | None = None
    agent_id: str | None = None
    severity: str = "high"
    details: dict = {}


class _SecurityEventResponse(_BaseModel):
    """Response returned to the SDK hook."""
    action: str = "allow"
    reason: str | None = None


# ── Output redaction helper ───────────────────────────────────────────────────

def _redact_strings(value: Any, redact) -> tuple[Any, bool]:
    """Apply ``redact`` to every string inside ``value``; structure and
    non-string values are kept, and an unchanged value is returned as is."""
    if isinstance(value, str):
        return redact(value) if value else (value, False)
    if isinstance(value, dict):
        changed = False
        result = {}
        for key, item in value.items():
            new_item, item_changed = _redact_strings(item, redact)
            result[key] = new_item
            changed = changed or item_changed
        return (result, True) if changed else (value, False)
    if isinstance(value, list):
        items = [_redact_strings(item, redact) for item in value]
        if any(changed for _, changed in items):
            return [item for item, _ in items], True
        return value, False
    return value, False


def _redact_event(event: dict, full_scan_types: set[str] | tuple = ()) -> tuple[dict, bool]:
    """Redact one agent event, whatever its type.

    GitHub tokens go from ``content`` and ``metadata`` of every event. Synced
    credential values are scanned only in the ``content`` of ``full_scan_types``.
    """
    if _credential_guard is None:
        return event, False
    token_only = _credential_guard.redact_github_tokens
    full = _credential_guard.redact if event.get("type") in full_scan_types else token_only
    result = event
    was_redacted = False
    for field, redact in (("content", full), ("metadata", token_only)):
        if field not in event:
            continue
        new_value, changed = _redact_strings(event[field], redact)
        if changed:
            if result is event:
                result = dict(event)
            result[field] = new_value
            was_redacted = True
    return result, was_redacted


async def _redacted_event_stream(source_generator, session_id: str | None = None):
    """
    Wrap an SSE event generator and redact known credential values from agent output.

    Scans SSE events of type "assistant" and "tool" for sensitive values tracked
    by the CredentialGuard singleton, and every event for GitHub tokens. Matching values are replaced with
    ***REDACTED*** before the event reaches the client.

    When a redaction occurs, an async fire-and-forget security event is reported
    to the backend via the /security/report proxy.

    Args:
        source_generator: Async generator yielding raw SSE strings ("data: {...}\n\n")
        session_id: Backend session ID for security event attribution (optional)
    """
    # Types of SSE events whose content should be scanned
    REDACT_EVENT_TYPES = {"assistant", "tool"}

    async for sse_line in source_generator:
        if not _CREDENTIAL_GUARD_AVAILABLE or _credential_guard is None:
            yield sse_line
            continue

        # SSE format: "data: <json>\n\n" — extract the JSON payload
        if not sse_line.startswith("data: "):
            yield sse_line
            continue

        try:
            payload_str = sse_line[len("data: "):].rstrip()
            chunk = json.loads(payload_str)
        except (json.JSONDecodeError, ValueError):
            yield sse_line
            continue

        if not isinstance(chunk, dict):
            yield sse_line
            continue

        event_type = chunk.get("type", "")
        chunk, was_redacted = _redact_event(chunk, REDACT_EVENT_TYPES)
        if was_redacted:
            sse_line = f"data: {json.dumps(chunk)}\n\n"
            # Fire-and-forget report — does not block the stream
            try:
                from .security.event_reporter import SecurityEventReporter
                _reporter = SecurityEventReporter()
                asyncio.create_task(
                    _reporter.report_async(
                        event_type="OUTPUT_REDACTED",
                        session_id=session_id,
                        severity="medium",
                        details={"event_subtype": event_type},
                    )
                )
            except Exception:
                pass  # Non-critical — redaction still happened

        yield sse_line

# Environment variables (set from .env file via docker-compose)
ENV_ID = os.getenv("ENV_ID", "unknown")
AGENT_ID = os.getenv("AGENT_ID", "unknown")
ENV_NAME = os.getenv("ENV_NAME", "unknown")
# The agent auth token is read per request via core.agent_token (it rotates
# in a kept container when delivered as a file); never cache it here.
WORKSPACE_DIR = os.getenv("CLAUDE_CODE_WORKSPACE", "/app/workspace")

# Initialize agent environment service
agent_env_service = AgentEnvService(WORKSPACE_DIR)


async def _store_session_context(request: ChatRequest) -> None:
    """Store session context from the request into the active session manager.

    Handles both the legacy single-context API and the new per-session
    HMAC-verified context storage.
    """
    if not (request.session_state and "session_context" in request.session_state):
        return

    context_data = {
        **request.session_state["session_context"],
        "session_id": request.session_id,
        "backend_session_id": request.backend_session_id,
        "mode": request.mode,
    }
    # Legacy single-context (backward compat)
    await active_session_manager.set_current_context(context_data)
    # Per-session context with HMAC verification
    if request.backend_session_id:
        await active_session_manager.set_session_context(
            backend_session_id=request.backend_session_id,
            context=request.session_state["session_context"],
            signature=request.session_state.get("session_context_signature"),
        )


_plugin_repos_lock = asyncio.Lock()


async def _store_plugin_repos(request: ChatRequest) -> None:
    """Write the repositories the agent's plugins need, before the engine starts.

    A failure never costs the turn: the agent's scripts then say the list can't
    be read, or that Cinna provides none.
    """
    payload = (request.session_state or {}).get("plugin_repos")
    # One at a time: a second session must not start OpenCode between the
    # first one's environment change and its stop.
    async with _plugin_repos_lock:
        try:
            env_changed = await asyncio.to_thread(
                repos_file.apply, payload, Path(WORKSPACE_DIR)
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("Could not write the agent's repositories: %s", exc)
            return
        if env_changed:
            # OpenCode copies the environment when it starts.
            await sdk_manager.stop_opencode_servers()


async def _reopen_plugin_mcp(request: ChatRequest) -> None:
    """Let OpenCode see again the tools of servers that were closed to the last run.

    It keeps its list of tools as long as it runs; Claude Code asks each time.
    """
    if not (request.session_state or {}).get("plugin_mcp_open"):
        return
    if plugin_mcp.take_answered_empty():
        sdk_manager.restart_opencode_when_idle()


def _build_extra_instructions_block(
    include_extra_instructions: str | None,
    extra_instructions_prepend: str | None,
) -> str | None:
    """
    Assemble a one-time <extra_instructions> block from a file path and optional prepend text.

    Reads the file at the absolute path given by ``include_extra_instructions`` and wraps it
    (together with any ``extra_instructions_prepend`` text) in an XML block that is meant to
    be prepended to the user message before the SDK call.

    This function is fully generic — it only knows about an absolute path and optional prepend
    text; no webapp-specific logic lives here. Any feature can reuse it by passing a different
    path and prepend string.

    Returns:
        The assembled block string, or None if both arguments are absent.
        If the file is missing/unreadable, the block is assembled without file contents and a
        warning is logged — the prepend text is still included so the agent retains orientation.
    """
    if not include_extra_instructions and not extra_instructions_prepend:
        return None

    parts: list[str] = []

    if extra_instructions_prepend:
        parts.append(extra_instructions_prepend)

    if include_extra_instructions:
        file_path = Path(include_extra_instructions)
        try:
            file_contents = file_path.read_text(encoding="utf-8")
            parts.append(file_contents)
        except FileNotFoundError:
            logger.warning(
                "include_extra_instructions file not found: %s — skipping file contents",
                include_extra_instructions,
            )
        except Exception as exc:
            logger.warning(
                "Failed to read include_extra_instructions file %s: %s — skipping file contents",
                include_extra_instructions,
                exc,
            )

    if not parts:
        return None

    body = "\n\n".join(parts)
    return f"<extra_instructions>\n{body}\n</extra_instructions>"


async def verify_auth_token(authorization: Annotated[str | None, Header()] = None) -> None:
    """
    Verify the Authorization header contains the correct bearer token.

    Args:
        authorization: Authorization header value (e.g., "Bearer <token>")

    Raises:
        HTTPException: 401 if the token is missing or invalid; 503
            ``agent_token_unavailable`` if auth is configured but the token
            can't be read (fail closed, a container fault, not a bad caller)
    """
    expected = current_agent_token()
    if not expected:
        if token_required():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="agent_token_unavailable",
            )
        # No auth configured at all: allow all requests (backward compatibility)
        return

    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization header"
        )

    # Expected format: "Bearer <token>"
    try:
        scheme, token = authorization.split(" ", 1)
        if scheme.lower() != "bearer":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid authentication scheme. Expected 'Bearer'"
            )

        if not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid authentication token"
            )
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Authorization header format. Expected 'Bearer <token>'"
        )


def _websocket_auth_close_code(websocket: WebSocket) -> int | None:
    """None when the WS upgrade is authorised, else the close code to send.

    Mirrors ``verify_auth_token``: 1008 for a missing or wrong bearer, 1011
    when auth is configured but the token can't be read, and no check at all
    in legacy no-token mode. The handlers close before ``accept()``, so the
    ASGI server rejects the upgrade and clients see HTTP 403 for both cases;
    the code only distinguishes them in server logs and tests.
    """
    expected = current_agent_token()
    if not expected:
        return 1011 if token_required() else None
    auth_header = websocket.headers.get("authorization", "")
    token = ""
    if auth_header.lower().startswith("bearer "):
        token = auth_header.split(" ", 1)[1]
    if not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
        return 1008
    return None


@router.get("/health")
async def health_check() -> HealthCheckResponse:
    """
    Health check endpoint.

    Used by:
    - Docker HEALTHCHECK
    - Backend EnvironmentAdapter health checks
    - Monitoring systems
    """
    return HealthCheckResponse(
        status="healthy",
        timestamp=datetime.utcnow(),
        uptime=0,  # TODO: Calculate actual uptime
        message=f"Agent server running (env={ENV_NAME}, env_id={ENV_ID})"
    )


@router.post("/security/report")
async def proxy_security_event(event: _SecurityEventReport) -> _SecurityEventResponse:
    """
    Proxy a security event from an SDK hook to the backend blockable endpoint.

    Called by credential_guard_hook.py (Claude Code hook) and ADK inline
    interceptors. Does NOT require the AGENT_AUTH_TOKEN header — this endpoint
    is on localhost and only accessible inside the container.

    Forwards to backend POST /api/v1/security-events/report with the
    AGENT_AUTH_TOKEN attached. Returns the action decision to the caller.

    Fail-open: if the backend is unreachable or times out, returns action="allow".
    """
    if not _HTTPX_AVAILABLE:
        logger.warning("httpx not available — security event proxy returning allow")
        return _SecurityEventResponse(action="allow")

    backend_url = os.getenv("BACKEND_URL", "http://host.docker.internal:8000")
    auth_token = current_agent_token()

    if not auth_token:
        if token_required():
            # Fail-open policy unchanged (plan §12 Q2); a missing token while
            # auth is configured is a container fault, so it logs at error.
            logger.error("Agent auth token unavailable — security event proxy returning allow")
        else:
            logger.warning("AGENT_AUTH_TOKEN not set — security event proxy returning allow")
        return _SecurityEventResponse(action="allow")

    try:
        async with _httpx.AsyncClient(timeout=3.0) as client:
            response = await client.post(
                f"{backend_url}/api/v1/security-events/report",
                json=event.model_dump(),
                headers={
                    "Authorization": f"Bearer {auth_token}",
                    "X-Agent-Env-Id": ENV_ID,
                },
            )
            response.raise_for_status()
            data = response.json()
            return _SecurityEventResponse(
                action=data.get("action", "allow"),
                reason=data.get("reason"),
            )
    except Exception as exc:
        logger.warning(
            "Backend unreachable for security event proxy (fail-open): %s", exc
        )
        return _SecurityEventResponse(action="allow")


@router.post("/config/settings", dependencies=[Depends(verify_auth_token)])
async def set_config(config: dict):
    """Set agent configuration"""
    # TODO: Implement configuration storage
    return {"status": "ok"}


@router.post("/chat", dependencies=[Depends(verify_auth_token)])
async def chat(request: ChatRequest) -> ChatResponse:
    """
    Handle chat messages.

    Uses Claude SDK for both building and conversation modes.
    SDK configuration (Anthropic vs MiniMax) is determined by settings files in the environment.
    """
    # Mirror a rotated file token into os.environ before SDK subprocesses
    # (and the workspace scripts they run) are spawned or reused.
    export_to_environ()

    await _store_session_context(request)
    await _store_plugin_repos(request)
    await _reopen_plugin_mcp(request)

    # Assemble one-time extra instructions block (if requested by backend)
    extra_block = _build_extra_instructions_block(
        request.include_extra_instructions,
        request.extra_instructions_prepend,
    )
    effective_message = (
        f"{extra_block}\n\n{request.message}" if extra_block else request.message
    )

    response_content = []
    new_session_id = request.session_id

    try:
        async for chunk in sdk_manager.send_message_stream(
            message=effective_message,
            session_id=request.session_id,
            backend_session_id=request.backend_session_id,
            system_prompt=request.system_prompt,  # Only use explicit override if provided
            mode=request.mode,
            session_state=request.session_state,
            session_protocol=request.session_protocol,
        ):
            # Capture session ID from session_created event
            if chunk["type"] == "session_created":
                new_session_id = chunk["session_id"]

            # Collect content
            if chunk.get("content"):
                response_content.append(chunk["content"])
    finally:
        await active_session_manager.clear_context()
        if request.backend_session_id:
            await active_session_manager.cleanup_session_context(request.backend_session_id)

    return ChatResponse(
        response="\n".join(response_content),
        session_id=new_session_id,
        metadata={"mode": request.mode}
    )


@router.post("/chat/stream", dependencies=[Depends(verify_auth_token)])
async def chat_stream(request: ChatRequest):
    """
    Stream chat responses using Server-Sent Events (SSE).

    Each event is a JSON object with:
    {
      "type": "assistant" | "tool" | "result" | "error" | "session_created",
      "content": str,
      "session_id": str,
      ...
    }

    SDK configuration (Anthropic vs MiniMax) is determined by settings files in the environment.
    """
    logger.info(f"Starting stream for mode={request.mode}, sdk_session_id={request.session_id}, backend_session_id={request.backend_session_id}, message={request.message[:50]}...")

    # Mirror a rotated file token into os.environ before SDK subprocesses
    # (and the workspace scripts they run) are spawned or reused.
    export_to_environ()

    await _store_session_context(request)
    await _store_plugin_repos(request)
    await _reopen_plugin_mcp(request)

    # Assemble one-time extra instructions block (if requested by backend)
    extra_block = _build_extra_instructions_block(
        request.include_extra_instructions,
        request.extra_instructions_prepend,
    )
    effective_message = (
        f"{extra_block}\n\n{request.message}" if extra_block else request.message
    )
    if extra_block:
        logger.info(
            "Prepending extra_instructions block (%d chars) to message for backend_session_id=%s",
            len(extra_block),
            request.backend_session_id,
        )

    async def event_stream():
        """Generate SSE events from SDK stream"""
        event_count = 0
        session_id_for_cleanup = request.session_id
        try:
            logger.info("Calling sdk_manager.send_message_stream()...")
            async for chunk in sdk_manager.send_message_stream(
                message=effective_message,
                session_id=request.session_id,
                backend_session_id=request.backend_session_id,
                system_prompt=request.system_prompt,  # Only use explicit override if provided
                mode=request.mode,
                session_state=request.session_state,
                session_protocol=request.session_protocol,
            ):
                event_count += 1
                logger.info(f"[Stream event #{event_count}] Received chunk type={chunk.get('type')}, content_length={len(chunk.get('content', ''))}")

                # Capture session_id for cleanup if this is a new session
                if chunk.get("type") == "session_created" and chunk.get("session_id"):
                    session_id_for_cleanup = chunk.get("session_id")

                # Format as SSE event
                event_data = json.dumps(chunk)
                try:
                    yield f"data: {event_data}\n\n"
                except (ConnectionResetError, BrokenPipeError) as conn_error:
                    logger.warning(f"Client disconnected while streaming (event #{event_count}): {conn_error}")
                    # Backend disconnected - SDK manager will continue and clean up in finally block
                    # We can't send more data, so break the loop
                    break

            logger.info(f"SDK stream completed. Total events: {event_count}")

            # Send done event
            logger.info("Sending final done event")
            try:
                # protocol_version advertises the `cinna` task tools to the
                # backend: from 1, a delegated or automated task's session
                # must end with tasks_report instead of auto-completing.
                done_event = {'type': 'done', 'protocol_version': TASK_PROTOCOL_VERSION}
                yield f"data: {json.dumps(done_event)}\n\n"
            except (ConnectionResetError, BrokenPipeError) as conn_error:
                logger.warning(f"Client disconnected before done event: {conn_error}")

        except Exception as e:
            logger.error(f"Stream error: {e}", exc_info=True)
            error_event = json.dumps({
                "type": "error",
                "content": str(e),
                "error_type": type(e).__name__,
            })
            try:
                yield f"data: {error_event}\n\n"
            except (ConnectionResetError, BrokenPipeError):
                logger.warning("Client disconnected before error event could be sent")
        finally:
            await active_session_manager.clear_context()
            if request.backend_session_id:
                await active_session_manager.cleanup_session_context(request.backend_session_id)

    return StreamingResponse(
        _redacted_event_stream(event_stream(), session_id=request.backend_session_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # Disable nginx buffering
        }
    )


@router.post("/chat/interrupt/{session_id}", dependencies=[Depends(verify_auth_token)])
async def interrupt_session(session_id: str):
    """
    Request interrupt for an active streaming session.

    This sets an interrupt flag that will be checked during message streaming.
    The actual SDK interrupt() is called from within the streaming loop.

    Args:
        session_id: External SDK session ID

    Returns:
        Status indicating if interrupt was requested
    """
    logger.info(f"Interrupt request received for session: {session_id}")

    success = await active_session_manager.request_interrupt(session_id)

    if success:
        return {
            "status": "ok",
            "message": f"Interrupt requested for session {session_id}",
            "session_id": session_id
        }
    else:
        # Session not found or not active - this is OK, might have just finished
        logger.info(f"Interrupt request for inactive session {session_id} (may have completed)")
        return {
            "status": "not_found",
            "message": f"Session {session_id} is not currently active (may have completed)",
            "session_id": session_id
        }


@router.get("/runtime/manifest", dependencies=[Depends(verify_auth_token)])
async def get_runtime_manifest_route() -> dict:
    """What this environment's image ships and what actually runs.

    ``{"manifest": <image manifest JSON or null>, "live": {"opencode",
    "claude_code_cli", "claude_agent_sdk"}}`` — ``live`` from the binaries'
    ``--version`` and the installed SDK distribution (``null`` when absent),
    cached for the process lifetime. ``manifest`` is null on images built
    before versioning.
    """
    return await asyncio.to_thread(runtime_manifest.get_runtime_manifest)


@router.get("/sdk/sessions", dependencies=[Depends(verify_auth_token)])
async def list_sdk_sessions():
    """List active SDK sessions (for debugging)"""
    # Note: Claude SDK client doesn't maintain persistent sessions
    # Each request creates a new client that connects/disconnects
    return {
        "message": "SDK sessions are created per-request and not tracked",
        "active_sessions": [],
        "count": 0
    }


@router.delete("/sdk/sessions/{session_id}", dependencies=[Depends(verify_auth_token)])
async def close_sdk_session(session_id: str):
    """Close an SDK session"""
    # Note: Claude SDK sessions are managed by resuming with session_id
    # No explicit close needed - they're stateless on server side
    return {
        "status": "ok",
        "message": f"Session {session_id} will be automatically cleaned up"
    }


@router.get("/session/context")
async def get_session_context(session_id: str | None = Query(default=None)):
    """
    Get session context metadata.

    This endpoint is available without authentication (localhost-only, internal to container).
    Agent scripts can call this to determine if the current session is email-initiated,
    whether they're running as a clone, and what the parent agent is.

    Args:
        session_id: Backend session ID to look up specific session context.
                    If provided, returns HMAC-verified per-session context.
                    If omitted, falls back to legacy current-session context.

    Returns:
        Session context dict with integration_type, agent_id, bundle_id, etc.
        Returns 404 if session_id is provided but not found.
        Returns empty context if no session is currently active (legacy mode).
    """
    # Per-session lookup (preferred path)
    if session_id:
        context = await active_session_manager.get_session_context(session_id)
        if context:
            return context
        raise HTTPException(status_code=404, detail=f"No context found for session_id={session_id}")

    # Legacy fallback: return single current context
    context = await active_session_manager.get_current_context()
    if context:
        return context
    return {
        "session_id": None,
        "backend_session_id": None,
        "integration_type": None,
        "agent_id": None,
        "bundle_id": None,
        "bundle_uuid": None,
        "is_publisher_install": False,
        "mode": None,
    }


@router.get("/config/agent-prompts", dependencies=[Depends(verify_auth_token)])
async def get_agent_prompts() -> AgentPromptsResponse:
    """
    Get current agent prompts from docs files.

    Returns the content of:
    - ./docs/WORKFLOW_PROMPT.md
    - ./docs/ENTRYPOINT_PROMPT.md
    - ./docs/REFINER_PROMPT.md

    These files are maintained by the building agent and define how the
    workflow should operate in conversation mode.
    """
    workflow_prompt, entrypoint_prompt, refiner_prompt = agent_env_service.get_agent_prompts()
    workflow_mtime, entrypoint_mtime, refiner_mtime = agent_env_service.get_agent_prompt_mtimes()

    return AgentPromptsResponse(
        workflow_prompt=workflow_prompt,
        entrypoint_prompt=entrypoint_prompt,
        refiner_prompt=refiner_prompt,
        workflow_prompt_mtime=workflow_mtime,
        entrypoint_prompt_mtime=entrypoint_mtime,
        refiner_prompt_mtime=refiner_mtime,
    )


@router.get("/prompt/building", dependencies=[Depends(verify_auth_token)])
async def get_building_prompt(
    bundle_id: Annotated[str | None, Query(max_length=255)] = None,
):
    """
    Assemble and return the building mode system prompt.

    Returns the full assembled prompt that the building agent would receive,
    along with the individual raw parts and environment settings. Used by the
    CLI to display and diff the building context during local development.

    Response:
    {
        "building_prompt": "...",
        "building_prompt_parts": { ... },
        "prompt_files": {
            "WEBAPP_BUILDING.md": "...",
            "COMPLEX_AGENT_DESIGN.md": "..."
        },
        "settings": { ... },
        "platform_skills": [{"name": "cinna-dashboards", "kit_path": "skills/cinna-dashboards"}, ...]
    }

    ``bundle_id`` (optional) is the agent's bundle id. It is passed to the
    prompt generator as ``session_context={"bundle_id": ...}`` — the same key
    the chat session context carries — so the Dashboards section prints the
    ``cinna://component/bundle:<bundle_id>/`` reference. Without it the
    section falls back to naming the component in plain words.

    ``platform_skills`` lists the platform skills projected from
    ``/app/core/skills``; ``kit_path`` is each one's path inside the Local
    Agent Kit, which a CLI workspace reads instead (it never syncs
    ``/app/core``).

    ``prompt_files`` ships the contents of the companion guides in
    ``/app/core/prompts/`` (everything except ``BUILDING_AGENT.md`` itself)
    so the CLI can mirror them next to ``BUILDING_AGENT.md`` in the local
    workspace. Without this, ``./WEBAPP_BUILDING.md`` and
    ``./COMPLEX_AGENT_DESIGN.md`` references in the building prompt won't
    resolve in live-sync mode.
    """
    try:
        prompt_gen = PromptGenerator(WORKSPACE_DIR)

        # Generate assembled building mode prompt
        session_context = {"bundle_id": bundle_id} if bundle_id else None
        prompt_result = prompt_gen.generate_building_mode_prompt(session_context)
        if prompt_result and isinstance(prompt_result, dict):
            building_prompt = prompt_result.get("append", "")
        else:
            building_prompt = ""

        # Collect individual raw parts
        knowledge_topics_str = prompt_gen._get_knowledge_topics()
        if knowledge_topics_str:
            knowledge_topics = [t.strip() for t in knowledge_topics_str.split(",") if t.strip()]
        else:
            knowledge_topics = []

        building_prompt_parts = {
            "building_agent_md": prompt_gen.building_agent_prompt,
            "scripts_readme": prompt_gen._load_scripts_readme(),
            "workflow_prompt": prompt_gen._load_workflow_prompt(),
            "entrypoint_prompt": prompt_gen._load_entrypoint_prompt(),
            "refiner_prompt": prompt_gen._load_refiner_prompt(),
            "credentials_readme": prompt_gen._load_credentials_readme(),
            "knowledge_topics": knowledge_topics,
            "handover_config": prompt_gen._load_handover_prompt(),
            "plugin_instructions": None,
        }

        prompt_files: dict[str, str] = {}
        prompts_dir = Path("/app/core/prompts")
        if prompts_dir.is_dir():
            for entry in prompts_dir.iterdir():
                if not entry.is_file() or entry.suffix != ".md":
                    continue
                if entry.name == "BUILDING_AGENT.md":
                    continue
                try:
                    prompt_files[entry.name] = entry.read_text(encoding="utf-8")
                except OSError as e:
                    logger.warning("Could not read companion prompt %s: %s", entry.name, e)

        settings = {
            "agent_name": ENV_NAME,
            "template": None,
            "sdk_adapter_building": os.getenv("SDK_ADAPTER_BUILDING"),
            # Resolved per-mode model (from the central model catalog). Reflects
            # the active model for each mode — a tier word, concrete id, or the
            # user's model_override_* when set.
            "model_building": os.getenv("MODEL_BUILDING"),
            "model_conversation": os.getenv("MODEL_CONVERSATION"),
        }

        return {
            "building_prompt": building_prompt,
            "building_prompt_parts": building_prompt_parts,
            "prompt_files": prompt_files,
            "settings": settings,
            "platform_skills": prompt_gen.platform_skills(),
        }

    except Exception as e:
        logger.error(f"Failed to assemble building prompt: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to assemble building prompt: {str(e)}"
        )


@router.post("/config/agent-prompts", dependencies=[Depends(verify_auth_token)])
async def update_agent_prompts(prompts: AgentPromptsUpdate):
    """
    Update agent prompts in docs files.

    Updates the content of:
    - ./docs/WORKFLOW_PROMPT.md (if workflow_prompt is provided)
    - ./docs/ENTRYPOINT_PROMPT.md (if entrypoint_prompt is provided)
    - ./docs/REFINER_PROMPT.md (if refiner_prompt is provided)

    This is used by the backend to sync manually edited prompts to the agent environment.
    """
    try:
        updated_files = agent_env_service.update_agent_prompts(
            workflow_prompt=prompts.workflow_prompt,
            entrypoint_prompt=prompts.entrypoint_prompt,
            refiner_prompt=prompts.refiner_prompt
        )

        return {
            "status": "ok",
            "message": f"Updated {len(updated_files)} file(s)",
            "updated_files": updated_files
        }
    except IOError as e:
        logger.error(f"Failed to update agent prompts: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to update agent prompts: {str(e)}"
        )


@router.get("/config/agent-handovers", dependencies=[Depends(verify_auth_token)])
async def get_agent_handover_config() -> AgentHandoverResponse:
    """
    Get current agent handover configuration from JSON file.

    Returns the content of ./docs/agent_handover_config.json containing:
    - handovers: Array of {id, name, prompt} objects for configured handovers
    - handover_prompt: Instructions to append to conversation mode system prompt
    """
    config = agent_env_service.get_agent_handover_config()

    return AgentHandoverResponse(
        handovers=config.get("handovers", []),
        handover_prompt=config.get("handover_prompt", "")
    )


@router.post("/config/agent-handovers", dependencies=[Depends(verify_auth_token)])
async def update_agent_handover_config(config: AgentHandoverUpdate):
    """
    Update agent handover configuration in JSON file.

    Updates ./docs/agent_handover_config.json with:
    - handovers: Array of configured handover targets (id, name, prompt)
    - handover_prompt: The configured handovers as prompt data (target and trigger per pair)

    This is called by the backend when user updates handover configurations in the UI.
    The handover_prompt is appended to the conversation mode system prompt; delegating
    itself goes through the `cinna` server's tasks_targets / tasks_create.
    """
    try:
        agent_env_service.update_agent_handover_config(
            handovers=config.handovers,
            handover_prompt=config.handover_prompt
        )

        return {
            "status": "ok",
            "message": f"Updated agent handover config with {len(config.handovers)} handover(s)"
        }
    except IOError as e:
        logger.error(f"Failed to update agent handover config: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to update agent handover config: {str(e)}"
        )


@router.post("/config/credentials", dependencies=[Depends(verify_auth_token)])
async def update_credentials(credentials: CredentialsUpdate):
    """
    Update credentials in workspace credentials directory.

    Creates two files:
    - ./credentials/credentials.json (full credentials data)
    - ./credentials/README.md (redacted documentation for agent prompt)

    This is called by the backend when:
    - Environment starts (sync credentials)
    - User updates credentials
    """
    try:
        updated_files = agent_env_service.update_credentials(
            credentials_json=credentials.credentials_json,
            credentials_readme=credentials.credentials_readme,
            service_account_files=credentials.service_account_files,
            ssh_keys=credentials.ssh_keys,
            secret_files=credentials.secret_files,
        )

        return {
            "status": "ok",
            "message": f"Updated {len(updated_files)} file(s)",
            "updated_files": updated_files
        }
    except IOError as e:
        logger.error(f"Failed to update credentials: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to update credentials: {str(e)}"
        )


def _plugin_mcp_signature() -> str:
    """The servers Cinna signs in to, and how each is open.

    Apart from the plugin set: signing in or out changes it, and that must not
    stop a turn under way, as a changed plugin does. OpenCode starts afresh
    when none runs.
    """
    try:
        active = agent_env_service.get_plugins_settings().get("active_plugins") or []
        return json.dumps(
            sorted(
                (
                    str(p.get("marketplace_name") or ""),
                    str(p.get("plugin_name") or ""),
                    plugin_mcp.servers_of(p.get("marketplace_name"), p.get("plugin_name")),
                )
                for p in active
                if isinstance(p, dict)
            ),
            sort_keys=True,
        )
    except Exception as e:  # noqa: BLE001 — a signature is never worth failing on
        logger.warning("Could not read plugin settings for change detection: %s", e)
        return ""


def _active_plugin_signature() -> list[tuple]:
    """Identity of the per-mode active plugin set, for change detection.

    Deliberately excludes ``allowed_tools`` (which shares ``settings.json`` but
    has no bearing on the OpenCode config) so approving a tool is not mistaken
    for a plugin change. Signing in is not one either: see
    ``_plugin_mcp_signature``.
    """
    # The whole body is guarded, not just the read: settings.json lives in the
    # agent-writable workspace, so a hand-edited entry (a null `path`, say)
    # must not 500 a plugin install through a helper whose only job is deciding
    # whether to restart a server.
    try:
        active = agent_env_service.get_plugins_settings().get("active_plugins") or []
        return sorted(
            (
                str(p.get("marketplace_name") or ""),
                str(p.get("plugin_name") or ""),
                str(p.get("path") or ""),
                bool(p.get("conversation_mode")),
                bool(p.get("building_mode")),
            )
            for p in active
            if isinstance(p, dict)
        )
    except Exception as e:  # noqa: BLE001 — a signature is never worth failing on
        # Logged, because the consequence is a restart that silently does not
        # happen. An unreadable settings.json also means the next server start
        # would see nothing either, so skipping the restart loses nothing — but
        # the decision should still leave a trace.
        logger.warning(
            "Could not read plugin settings for change detection: %s", e
        )
        return []


@router.post(
    "/config/plugins",
    dependencies=[Depends(verify_auth_token)],
    response_model=PluginsInstallResponse,
)
async def install_plugins(manifest: PluginManifest) -> PluginsInstallResponse:
    """
    Install plugins declaratively from a manifest (container-local install).

    Repurposed from the old base64 file-push: the backend now sends only the
    manifest (git coordinates + per-mode flags). This endpoint writes
    ``plugins/manifest.json``, runs the install routine (git-fetches marketplace
    plugins at the pinned ref into ``/app/workspace/plugins/``, verifies
    bundle-seeded plugins, prunes removed ones, regenerates ``settings.json``),
    and returns a per-plugin result list.

    Errors are non-blocking: a plugin that fails to fetch is reported in
    ``results`` and excluded from ``settings.json`` — it never breaks the call.

    Called by the backend on:
    - Environment start / rebuild (re-ensure from the persisted manifest)
    - Plugin install / uninstall / toggle / upgrade
    """
    # Snapshot the per-mode active-plugin set so we can tell a real plugin
    # change from a no-op re-ensure. This endpoint is NOT only the plugin
    # mutation path: env start and every tool approval reach it through
    # `adapter.set_plugins`, and the container routine is idempotent, so the
    # result statuses alone would report "nothing happened" for an uninstall or
    # a per-mode toggle and "something happened" for neither.
    plugins_before = _active_plugin_signature()
    mcp_before = _plugin_mcp_signature()

    plugin_mcp.store([entry.model_dump() for entry in manifest.plugins])

    try:
        results = agent_env_service.install_plugins(manifest.model_dump())
    except Exception as e:
        # The routine is designed to return results rather than raise, but guard
        # against unexpected failures so env start never breaks.
        logger.error(f"Plugin install routine failed: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to install plugins: {str(e)}",
        )

    await asyncio.to_thread(github_access.apply, manifest.github)
    # Ready the copies the engines load, so the next message doesn't wait for it.
    await asyncio.to_thread(agent_env_service.get_active_plugins_for_mode, "conversation")

    installed = sum(1 for r in results if r.get("status") == "installed")
    failed = sum(1 for r in results if r.get("status") == "failed")
    skipped = sum(1 for r in results if r.get("status") == "skipped")

    # OpenCode reads its plugin-derived config (MCP servers, plugin `skills`
    # paths, slash commands) once, when `opencode serve` starts. Stop the
    # per-mode servers so the next message relaunches with what we just
    # installed; without this a freshly installed plugin's skills stay invisible
    # until the container restarts. Claude Code needs nothing — it spawns a
    # fresh CLI per message.
    #
    # Gated, because a restart costs ~30s AND kills any stream in flight: only
    # when files were fetched (install / upgrade / a failure that may have left
    # a partial tree) or the active set itself moved (uninstall, per-mode
    # toggle). A tool approval or an env-start re-ensure changes neither and
    # must leave a live server alone.
    if installed or failed or _active_plugin_signature() != plugins_before:
        await sdk_manager.stop_opencode_servers()
    elif _plugin_mcp_signature() != mcp_before:
        sdk_manager.restart_opencode_when_idle()

    return PluginsInstallResponse(
        status="ok",
        results=results,
        installed_count=installed,
        failed_count=failed,
        skipped_count=skipped,
    )


@router.get("/config/plugins/settings", dependencies=[Depends(verify_auth_token)])
async def get_plugins_settings() -> PluginsSettingsResponse:
    """
    Get current plugins settings from settings.json.

    Returns the active plugins configuration including:
    - marketplace_name: Name of the marketplace
    - plugin_name: Name of the plugin
    - path: Full path to plugin in workspace
    - conversation_mode: Whether plugin is enabled for conversation mode
    - building_mode: Whether plugin is enabled for building mode
    """
    settings = agent_env_service.get_plugins_settings()

    # Convert to PluginInfo models
    from .models import PluginInfo

    active_plugins = [
        PluginInfo(
            marketplace_name=p.get("marketplace_name", ""),
            plugin_name=p.get("plugin_name", ""),
            path=p.get("path", ""),
            conversation_mode=p.get("conversation_mode", False),
            building_mode=p.get("building_mode", False),
            version=p.get("version"),
            commit_hash=p.get("commit_hash"),
        )
        for p in settings.get("active_plugins", [])
    ]

    return PluginsSettingsResponse(active_plugins=active_plugins)


@router.get("/config/skills", dependencies=[Depends(verify_auth_token)])
async def get_skills_index() -> SkillsIndexResponse:
    """Return the agent's skill index — local ``skills/`` plus plugin skills.

    The engine builds its OWN index from the projection (D5); this endpoint
    exists so the platform can show, cache and command over the same set. The
    ``hash`` is the workspace ``skills/`` tree hash, which is what the backend
    cache short-circuits on.

    Never 500s on a malformed skill: an unparseable folder comes back as a row
    carrying an ``error`` code, because a card that renders the problem is more
    useful than an endpoint that disappears on it.
    """
    index = agent_env_service.build_skills_index()
    return SkillsIndexResponse(**index)


@router.post(
    "/config/mcp-servers",
    dependencies=[Depends(verify_auth_token)],
    response_model=McpServersResponse,
)
async def set_mcp_servers(manifest: McpServerManifest) -> McpServersResponse:
    """
    Persist the per-mode MCP-provider server manifest (RD-5 baseline).

    The backend pushes the credential-derived remote MCP servers for both modes
    (conversation / building). This endpoint writes ``mcp/user_mcp.json`` (0o600
    — entries may carry a bearer token); the SDK adapters merge the matching
    mode's entries into the runtime MCP config at session start. The manifest is
    declarative (fully overwritten on each push), so a disconnected provider
    drops out on the next sync.

    Called by the backend on:
    - Environment start / rebuild (baseline from DB)
    - Credential connect / disconnect / mode toggle / OAuth refresh (live push)
    """
    try:
        counts = agent_env_service.set_mcp_servers(manifest.model_dump())
    except Exception as e:
        logger.error(f"Failed to set MCP servers: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to set MCP servers: {str(e)}",
        )

    return McpServersResponse(
        status="ok",
        conversation_count=counts.get("conversation_count", 0),
        building_count=counts.get("building_count", 0),
    )


@router.get("/workspace/tree", dependencies=[Depends(verify_auth_token)])
async def get_workspace_tree() -> WorkspaceTreeResponse:
    """
    Get complete workspace tree structure for files, logs, scripts, docs, app-data.

    Returns:
        JSON tree with all folders/files and folder summaries

    Response Example:
    {
      "files": {
        "name": "files",
        "type": "folder",
        "path": "files",
        "children": [...]
      },
      "logs": {...},
      "scripts": {...},
      "docs": {...},
      "app_data": {...},
      "summaries": {
        "files": {"fileCount": 42, "totalSize": 1048576},
        "logs": {"fileCount": 10, "totalSize": 204800},
        ...
      }
    }

    Error Handling:
    - 500: Workspace directory doesn't exist or not accessible
    """
    try:
        tree_data = agent_env_service.get_workspace_tree()
        return tree_data
    except IOError as e:
        logger.error(f"Failed to build workspace tree: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to build workspace tree: {str(e)}"
        )


# Artifact pulls report what the zip left out in this header (JSON list,
# ASCII-escaped, capped so it fits any proxy's header limit).
SKIPPED_HEADER = "X-Cinna-Skipped"
_SKIPPED_HEADER_MAX_CHARS = 8000


def _skipped_header_value(skipped: list[str]) -> str:
    listed: list[str] = []
    for index, item in enumerate(skipped):
        candidate = json.dumps(listed + [item], ensure_ascii=True)
        if len(candidate) > _SKIPPED_HEADER_MAX_CHARS - 40:
            listed.append(f"…and {len(skipped) - index} more")
            break
        listed.append(item)
    return json.dumps(listed, ensure_ascii=True)


# Tells the CLI that its ``exclude`` patterns were applied. An env-core that
# does not know them answers without it, and the CLI filters on extract.
SCOPE_APPLIED_HEADER = "X-Cinna-Scope-Applied"


class _ClosingIterator:
    """Steps and ``close`` never overlap, so closing cannot hit a running step."""

    def __init__(self, iterator: Iterator[bytes]) -> None:
        self._iterator = iterator
        self._lock = threading.Lock()

    def __iter__(self) -> "_ClosingIterator":
        return self

    def __next__(self) -> bytes:
        with self._lock:
            return next(self._iterator)

    def close(self) -> None:
        with self._lock:
            close = getattr(self._iterator, "close", None)
            if close is not None:
                close()


class _ClosingStreamingResponse(StreamingResponse):
    """Closes the body when the client is gone, so its open file does not wait for GC."""

    def __init__(self, content: Iterator[bytes], *args: Any, **kwargs: Any) -> None:
        self._closing = _ClosingIterator(content)
        super().__init__(self._closing, *args, **kwargs)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(self._closing.close)


def _zip_stream_response(
    sources: "Iterator[workspace_access.ZipSource] | list[workspace_access.ZipSource]",
    name: str,
    headers: dict[str, str] | None = None,
) -> StreamingResponse:
    """Send a zip while it is being built, so without a ``Content-Length``."""
    safe_name = re.sub(r"[^A-Za-z0-9._ -]", "_", name)
    return _ClosingStreamingResponse(
        workspace_access.stream_zip(sources),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name}.zip"',
            **(headers or {}),
        },
    )


@contextmanager
def _workspace_access_errors(action: str) -> Iterator[None]:
    """Turn workspace access failures into HTTP errors.

    A refusal has an object with a ``code`` as ``detail``; an I/O failure is a
    500 with a string.
    """
    try:
        yield
    except workspace_access.WorkspaceAccessError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)
    except OSError as e:
        logger.error(f"{action} failed: {e}")
        raise HTTPException(status_code=500, detail=f"{action} failed: {e}")


@router.get("/workspace/download/{path:path}", dependencies=[Depends(verify_auth_token)])
async def download_workspace_item(
    path: str,
    artifact: bool = Query(False),
    stream: bool = Query(False),
    exclude: Annotated[list[str] | None, Query()] = None,
):
    """
    Download a file or folder from workspace.

    ``?artifact=1`` (artifact publish only): a folder is zipped by
    ``create_artifact_zip``, which also skips symlinks pointing outside the
    folder, and every omission is listed in the ``X-Cinna-Skipped`` header.

    ``?stream=1`` (CLI clone only, folders only): the same zip, sent while it
    is built. ``exclude`` patterns (repeatable, see ``ExcludeMatcher``) work
    only together with it; they also leave out symlinks, and add the
    ``X-Cinna-Scope-Applied: 1`` header.

    Args:
        path: Relative path from workspace root (e.g., "files/data.csv" or "logs")

    Returns:
        - For files: StreamingResponse with file content
        - For folders: StreamingResponse with zip archive

    Headers:
    - Content-Disposition: attachment; filename="..."
    - Content-Type: application/octet-stream (file) or application/zip (folder)

    Security:
    - Path validation via validate_workspace_path()
    - Prevents directory traversal attacks
    - Rejects paths outside workspace

    Error Handling:
    - 400: Invalid path (contains .., absolute, etc.)
    - 404: Path doesn't exist
    - 500: I/O error during zip creation or file read
    """
    try:
        # Validate path
        absolute_path = (
            agent_env_service.validate_artifact_path(path)
            if artifact
            else agent_env_service.validate_workspace_path(path)
        )

        if not absolute_path.exists():
            raise HTTPException(status_code=404, detail=f"Path not found: {path}")

        if absolute_path.is_file():
            # Stream file directly
            filename = absolute_path.name

            async def file_stream():
                with open(absolute_path, 'rb') as f:
                    while chunk := f.read(65536):  # 64KB chunks
                        yield chunk

            return StreamingResponse(
                file_stream(),
                media_type="application/octet-stream",
                headers={
                    "Content-Disposition": f'attachment; filename="{filename}"',
                    "Content-Length": str(absolute_path.stat().st_size)
                }
            )
        elif stream and not artifact:
            patterns = exclude or []
            with _workspace_access_errors("Download"):
                sources = workspace_access.clone_sources(
                    agent_env_service.workspace_dir, absolute_path, patterns
                )
            return _zip_stream_response(
                sources,
                absolute_path.name or "workspace",
                {SCOPE_APPLIED_HEADER: "1"} if patterns else None,
            )
        else:
            # Create zip and stream
            extra_headers: dict[str, str] = {}
            if artifact:
                zip_path, skipped = agent_env_service.create_artifact_zip(path)
                extra_headers[SKIPPED_HEADER] = _skipped_header_value(skipped)
            else:
                zip_path = agent_env_service.create_workspace_zip(path)
            folder_name = absolute_path.name or "workspace"

            async def zip_stream():
                try:
                    with open(zip_path, 'rb') as f:
                        while chunk := f.read(65536):  # 64KB chunks
                            yield chunk
                finally:
                    # Clean up temp zip file
                    if zip_path.exists():
                        zip_path.unlink()

            return StreamingResponse(
                zip_stream(),
                media_type="application/zip",
                headers={
                    "Content-Disposition": f'attachment; filename="{folder_name}.zip"',
                    "Content-Length": str(zip_path.stat().st_size),
                    **extra_headers,
                }
            )

    except ValueError as e:
        # Path validation error
        raise HTTPException(status_code=400, detail=f"Invalid path: {str(e)}")
    except IOError as e:
        logger.error(f"Failed to download {path}: {e}")
        raise HTTPException(status_code=500, detail=f"Download failed: {str(e)}")


@router.get("/workspace/entries", dependencies=[Depends(verify_auth_token)])
async def list_workspace_entries(
    path: str = "",
    depth: Annotated[int, Query(ge=0, le=workspace_access.MAX_DEPTH)] = 1,
    since: str | None = None,
    exclude: Annotated[list[str] | None, Query()] = None,
) -> dict[str, Any]:
    """
    List files and folders below ``path`` with recursive sizes.

    ``depth=0`` gives the totals only. ``since`` (ISO, UTC by default) counts
    only files modified at or after it. At most 1000 entries; the totals always
    cover the whole subtree. ``credentials/`` and symlinks are left out.

    Errors: 400 invalid_path / invalid_pattern / invalid_since,
    403 path_not_allowed, 404 path_not_found.
    """
    with _workspace_access_errors("Workspace listing"):
        return await asyncio.to_thread(
            workspace_access.list_entries,
            agent_env_service.workspace_dir,
            path,
            depth=depth,
            since=since,
            exclude=exclude or [],
        )


@router.get("/workspace/archive", dependencies=[Depends(verify_auth_token)])
async def download_workspace_archive(
    path: str = "",
    since: str | None = None,
    max_bytes: Annotated[int | None, Query(ge=0)] = None,
    exclude: Annotated[list[str] | None, Query()] = None,
) -> StreamingResponse:
    """
    Stream a file or folder as a zip with workspace-relative names.

    Same selection as ``/workspace/entries``. No matching file gives an empty
    zip. Same errors, plus 413 too_large (with ``total_size`` and
    ``total_files``) when the uncompressed total is above ``max_bytes``.
    """
    with _workspace_access_errors("Workspace archive"):
        sources = await asyncio.to_thread(
            workspace_access.archive_sources,
            agent_env_service.workspace_dir,
            path,
            since=since,
            max_bytes=max_bytes,
            exclude=exclude or [],
        )
    return _zip_stream_response(sources, "workspace")


@router.put(
    "/workspace/file", response_model=None, dependencies=[Depends(verify_auth_token)]
)
async def put_workspace_file(
    request: Request, path: str, overwrite: bool = False
) -> dict[str, Any] | Response:
    """
    Write the raw request body to one workspace file, all or nothing.

    Creates missing parent folders. Errors: 400 invalid_path,
    403 path_not_allowed, 409 file_exists (without ``overwrite``),
    413 too_large (with ``max_bytes``).
    """
    content_length = request.headers.get("content-length", "")
    declared_size = int(content_length) if content_length.isdecimal() else None
    upload = workspace_access.FileUpload(
        agent_env_service.workspace_dir, path, overwrite=overwrite
    )
    try:
        with _workspace_access_errors("Workspace upload"):
            await asyncio.to_thread(upload.open, declared_size)
            async for chunk in request.stream():
                if chunk:
                    await asyncio.to_thread(upload.write, chunk)
            return await asyncio.to_thread(upload.commit)
    except ClientDisconnect:
        return Response(status_code=499)  # nobody is left to read it
    finally:
        upload.abort()


@router.post("/workspace/upload", dependencies=[Depends(verify_auth_token)])
async def upload_workspace_tarball(request: Request):
    """
    Accept a gzipped tar archive and extract it to the workspace directory.

    This is the reverse of GET /workspace/download/. Used by the CLI to push
    a local workspace snapshot into the running environment.

    Request:
    - Content-Type: application/tar+gzip
    - Body: raw .tar.gz bytes

    Response:
    {
        "status": "ok",
        "message": "Workspace updated",
        "files_extracted": 42
    }

    Security:
    - Validates auth token
    - Rejects archive entries with absolute paths or path traversal (..)
    - Verifies all resolved paths remain within workspace directory

    Error Handling:
    - 400: Archive contains path traversal entries
    - 500: Extraction failed
    """
    body = await request.body()
    try:
        files_extracted = agent_env_service.extract_workspace_tarball(body)
        return {
            "status": "ok",
            "message": "Workspace updated",
            "files_extracted": files_extracted,
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Invalid archive: {str(e)}")
    except IOError as e:
        logger.error(f"Failed to extract workspace tarball: {e}")
        raise HTTPException(status_code=500, detail=f"Extraction failed: {str(e)}")


@router.get("/workspace/manifest", dependencies=[Depends(verify_auth_token)])
async def get_workspace_manifest():
    """
    Return a SHA-256 manifest of all files in the workspace directory.

    Used by the CLI to diff local and remote workspace state before deciding
    what to push or pull.

    Response:
    {
        "files": {
            "scripts/main.py": {"sha256": "abc...", "size": 1234, "mtime": 1712567890.0},
            "docs/WORKFLOW_PROMPT.md": {"sha256": "def...", "size": 567, "mtime": 1712567800.0}
        }
    }

    Notes:
    - Hidden files and directories (names starting with ".") are excluded
    - Symlinks are excluded
    - Directories are not included — only regular files

    Error Handling:
    - 500: Workspace not accessible or manifest generation failed
    """
    try:
        manifest = agent_env_service.get_workspace_manifest()
        return {"files": manifest}
    except IOError as e:
        logger.error(f"Failed to generate workspace manifest: {e}")
        raise HTTPException(status_code=500, detail=f"Manifest generation failed: {str(e)}")


@router.post("/files/upload", response_model=FileUploadResponse, dependencies=[Depends(verify_auth_token)])
async def upload_file_to_workspace(
    file: UploadFile = File(...),
    filename: str = Form(...),
    subfolder: str = Form(""),
) -> FileUploadResponse:
    """
    Receive file from backend and store to workspace/app-data/uploads/.

    Persisted on the per-user app-data volume so uploads survive bundle
    updates and uninstall/reinstall (see Agent App Data feature).

    Request:
    - file: Binary file content (multipart/form-data)
    - filename: Suggested filename (will be sanitized)
    - subfolder: Optional subfolder within app-data/uploads/ (e.g., "task_TASK-1")
    - auth_token: Bearer token for authentication

    Response:
    {
        "path": "./app-data/uploads/document.pdf",
        "filename": "document.pdf",
        "size": 1234567,
        "message": "File uploaded successfully"
    }

    Security:
    - Validates auth token
    - Sanitizes filename (prevent directory traversal)
    - Handles filename conflicts (append _1, _2, etc.)
    """
    # Sanitize filename
    safe_filename = AgentEnvService.sanitize_filename(filename)

    # Determine uploads directory (with optional subfolder) — under the
    # per-user app-data volume rather than the bundle-owned workspace.
    uploads_dir = Path("/app/workspace/app-data/uploads")
    safe_subfolder = ""
    if subfolder:
        # Sanitize subfolder to prevent directory traversal
        safe_subfolder = AgentEnvService.sanitize_filename(subfolder)
        if safe_subfolder:
            uploads_dir = uploads_dir / safe_subfolder
    uploads_dir.mkdir(parents=True, exist_ok=True)

    # Handle filename conflicts
    final_filename = AgentEnvService.resolve_filename_conflict(safe_filename, uploads_dir)

    # Target path
    target_path = uploads_dir / final_filename

    # Write file
    content = await file.read()
    target_path.write_bytes(content)

    # Return relative path (what agent will see)
    relative_prefix = (
        f"./app-data/uploads/{safe_subfolder}" if safe_subfolder else "./app-data/uploads"
    )
    return FileUploadResponse(
        path=f"{relative_prefix}/{final_filename}",
        filename=final_filename,
        size=len(content),
        message="File uploaded successfully"
    )


# SQLite Database Endpoints

@router.get("/database/tables/{path:path}", dependencies=[Depends(verify_auth_token)])
async def get_database_tables(path: str) -> list[DatabaseTableEntry]:
    """
    Get list of tables and views from SQLite database.

    Args:
        path: Relative path to SQLite file from workspace root

    Returns:
        List of table/view entries with name and type

    Raises:
        400: Invalid path
        404: File not found
        500: Database error
    """
    try:
        tables = agent_env_service.get_database_tables(path)
        return [DatabaseTableEntry(**t) for t in tables]
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except IOError as e:
        if "not found" in str(e).lower():
            raise HTTPException(status_code=404, detail=str(e))
        raise HTTPException(status_code=500, detail=str(e))
    except Exception as e:
        logger.error(f"Error getting database tables for {path}: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get tables: {str(e)}")


@router.get("/database/schema/{path:path}", dependencies=[Depends(verify_auth_token)])
async def get_database_schema(path: str) -> SQLiteDatabaseSchema:
    """
    Get complete schema for SQLite database.

    Args:
        path: Relative path to SQLite file from workspace root

    Returns:
        Database schema with tables, views, and columns

    Raises:
        400: Invalid path
        404: File not found
        500: Database error
    """
    try:
        schema = agent_env_service.get_database_schema(path)
        return SQLiteDatabaseSchema(**schema)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except IOError as e:
        if "not found" in str(e).lower():
            raise HTTPException(status_code=404, detail=str(e))
        raise HTTPException(status_code=500, detail=str(e))
    except Exception as e:
        logger.error(f"Error getting database schema for {path}: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get schema: {str(e)}")


@router.post("/database/query", dependencies=[Depends(verify_auth_token)])
async def execute_database_query(request: SQLiteQueryRequest) -> SQLiteQueryResult:
    """
    Execute SQL query on SQLite database.

    For SELECT queries: returns paginated results
    For DML queries (INSERT/UPDATE/DELETE): returns rows_affected count

    Args:
        request: Query request with path, SQL, pagination, and timeout

    Returns:
        Query result with columns, rows, pagination info, and execution stats
    """
    try:
        result = agent_env_service.execute_query(
            relative_path=request.path,
            query=request.query,
            page=request.page,
            page_size=request.page_size,
            timeout_seconds=request.timeout_seconds
        )
        return SQLiteQueryResult(**result)
    except ValueError as e:
        # Path validation error
        return SQLiteQueryResult(
            columns=[],
            rows=[],
            total_rows=0,
            page=request.page,
            page_size=request.page_size,
            has_more=False,
            execution_time_ms=0,
            query_type="OTHER",
            rows_affected=None,
            error=str(e),
            error_type="file_error"
        )
    except Exception as e:
        logger.error(f"Error executing query on {request.path}: {e}")
        return SQLiteQueryResult(
            columns=[],
            rows=[],
            total_rows=0,
            page=request.page,
            page_size=request.page_size,
            has_more=False,
            execution_time_ms=0,
            query_type="OTHER",
            rows_affected=None,
            error=str(e),
            error_type="execution_error"
        )


# ── Webapp Endpoints ─────────────────────────────────────────────────────

WEBAPP_DIR = Path(WORKSPACE_DIR) / "webapp"
WEBAPP_SIZE_LIMIT_BYTES = 100 * 1024 * 1024  # 100MB
WEBAPP_FRAMEWORK_DIR = Path("/app/core/webapp-framework")


def _validate_webapp_path(path: str) -> Path:
    """Validate and resolve a webapp path, preventing traversal attacks."""
    # Reject obviously malicious patterns
    if ".." in path or path.startswith("/"):
        raise HTTPException(status_code=400, detail="Invalid path")
    resolved = (WEBAPP_DIR / path).resolve()
    if not str(resolved).startswith(str(WEBAPP_DIR.resolve())):
        raise HTTPException(status_code=400, detail="Path traversal not allowed")
    return resolved


@router.get("/webapp/status", dependencies=[Depends(verify_auth_token)])
async def get_webapp_status():
    """Return webapp metadata: exists, total size, file count, entry point, api endpoints."""
    webapp_dir = WEBAPP_DIR.resolve()
    if not webapp_dir.exists():
        return {
            "exists": False,
            "total_size_bytes": 0,
            "file_count": 0,
            "has_index": False,
            "api_endpoints": [],
        }

    total_size = 0
    file_count = 0
    for f in webapp_dir.rglob("*"):
        if f.is_file():
            total_size += f.stat().st_size
            file_count += 1

    has_index = (webapp_dir / "index.html").is_file()

    api_endpoints = []
    api_dir = webapp_dir / "api"
    if api_dir.is_dir():
        for f in api_dir.iterdir():
            if f.is_file() and f.suffix == ".py" and f.name != "__init__.py":
                api_endpoints.append(f.stem)

    return {
        "exists": True,
        "total_size_bytes": total_size,
        "file_count": file_count,
        "has_index": has_index,
        "api_endpoints": sorted(api_endpoints),
    }


@router.post("/webapp/api/{endpoint}", dependencies=[Depends(verify_auth_token)])
async def webapp_data_api(endpoint: str, request: Request):
    """Execute a Python data script in webapp/api/{endpoint}.py and return JSON."""
    # Strip .py extension if caller included it in the URL
    if endpoint.endswith(".py"):
        endpoint = endpoint[:-3]
    # Validate endpoint name: alphanumeric + underscores only
    if not re.match(r"^[a-zA-Z0-9_]+$", endpoint):
        raise HTTPException(status_code=400, detail="Invalid endpoint name")

    script_path = WEBAPP_DIR / "api" / f"{endpoint}.py"
    if not script_path.is_file():
        raise HTTPException(status_code=404, detail=f"Endpoint not found: {endpoint}")

    # Parse request body
    try:
        body = await request.json()
    except Exception:
        body = {}

    params = body.get("params", {})
    timeout = clamp_timeout(body.get("timeout", DEFAULT_TIMEOUT_S))

    try:
        result = await run_script(
            script_path,
            params,
            timeout_s=timeout,
            cwd=WEBAPP_DIR.parent,  # workspace root
            use_uv=False,  # webapp scripts run on the image's python, as always
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to execute script: {str(e)}")

    if result.start_error is not None:
        raise HTTPException(
            status_code=500, detail=f"Failed to execute script: {result.start_error}"
        )
    if result.reason == "timeout":
        raise HTTPException(status_code=504, detail=f"Script timed out after {timeout}s")
    if result.reason in ("failed", "too_large"):
        error = (
            f"Script output exceeded {MAX_STDOUT_BYTES} bytes"
            if result.reason == "too_large"
            else f"Script exited with code {result.exit_code}"
        )
        return Response(
            content=json.dumps({"error": error, "stderr": result.stderr_tail}),
            status_code=500,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    # Return stdout as printed. A non-JSON stdout (``bad_json``) is passed
    # through unchanged, as this route always has.
    return Response(
        content=result.value_bytes,
        status_code=200,
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/webapp/{path:path}", dependencies=[Depends(verify_auth_token)])
async def serve_webapp_file(path: str, request: Request):
    """Serve a static file from webapp/ with caching headers."""
    if not path or path == "":
        path = "index.html"

    file_path = _validate_webapp_path(path)

    if not file_path.is_file():
        # Fallback: serve context-bridge.js from the framework directory if not in webapp
        if path == "assets/context-bridge.js":
            framework_file = WEBAPP_FRAMEWORK_DIR / "context-bridge.js"
            if framework_file.is_file():
                file_path = framework_file

        if not file_path.is_file():
            raise HTTPException(status_code=404, detail=f"File not found: {path}")

    stat = file_path.stat()
    mtime = stat.st_mtime
    size = stat.st_size
    etag = f'"{int(mtime)}-{size}"'
    last_modified = formatdate(mtime, usegmt=True)

    # Handle conditional requests
    if_none_match = request.headers.get("if-none-match")
    if if_none_match and if_none_match == etag:
        return Response(status_code=304, headers={"ETag": etag, "Last-Modified": last_modified})

    if_modified_since = request.headers.get("if-modified-since")
    if if_modified_since:
        from email.utils import parsedate_to_datetime
        try:
            ims_dt = parsedate_to_datetime(if_modified_since)
            file_dt = datetime.utcfromtimestamp(mtime)
            if file_dt <= ims_dt:
                return Response(status_code=304, headers={"ETag": etag, "Last-Modified": last_modified})
        except Exception:
            pass

    content_type, _ = mimetypes.guess_type(file_path.name)
    if content_type is None:
        content_type = "application/octet-stream"

    return FileResponse(
        path=str(file_path),
        media_type=content_type,
        headers={
            "ETag": etag,
            "Last-Modified": last_modified,
            "Cache-Control": "no-cache",
        },
    )


# ── Agent REST API (cinna_api) Endpoints ─────────────────────────────────────
#
# These front the lazily-spawned uvicorn child that serves the agent's REST API.
# The child binds 127.0.0.1:<internal_port> and is reachable only through here.
#   GET  /agent-api/_status       → supervisor status (no child spawn)
#   GET  /agent-api/openapi.json  → import-only spec harvest (no child spawn)
#   ANY  /agent-api/proxy/{path}  → spawn child if needed, then forward
#
# Auth: these are protected by the same AGENT_AUTH_TOKEN as the rest of env-core
# (the backend attaches it), so only the platform proxy can reach them.

try:
    from core.cinna_api.supervisor import agent_api_supervisor as _agent_api_supervisor
    from core.cinna_api.supervisor import BASE_URL as _AGENT_API_CHILD_BASE_URL
    _AGENT_API_AVAILABLE = True
except Exception as _agent_api_import_exc:  # pragma: no cover - defensive
    _agent_api_supervisor = None  # type: ignore[assignment]
    _AGENT_API_CHILD_BASE_URL = ""
    _AGENT_API_AVAILABLE = False
    logger.warning("agent_api supervisor unavailable: %s", _agent_api_import_exc)

# Hop-by-hop / boundary headers that must not be forwarded verbatim to the child.
_AGENT_API_SKIP_HEADERS = {"host", "content-length", "connection", "authorization"}


@router.get("/agent-api/_status", dependencies=[Depends(verify_auth_token)])
async def agent_api_status():
    """Return the agent REST API build/run status (never spawns the child)."""
    if not _AGENT_API_AVAILABLE:
        return {"state": "error", "child_running": False, "has_app": False,
                "spec_available": False, "last_error": "agent_api supervisor unavailable"}
    return await _agent_api_supervisor.get_status()


@router.get("/agent-api/openapi.json", dependencies=[Depends(verify_auth_token)])
async def agent_api_openapi():
    """
    Return the harvested OpenAPI spec (import-only — no serving child spawned).

    Runs a short-lived one-shot subprocess that imports the agent's modules and
    calls ``app.openapi()``. A bad import surfaces as a 502 with the captured
    traceback so the owner sees boot failures without a request to the API.
    """
    if not _AGENT_API_AVAILABLE:
        raise HTTPException(status_code=503, detail="agent_api supervisor unavailable")
    try:
        spec = await _agent_api_supervisor.harvest_spec()
        return spec
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.api_route(
    "/agent-api/proxy/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
    dependencies=[Depends(verify_auth_token)],
)
async def agent_api_proxy(path: str, request: Request):
    """
    Forward an HTTP request to the agent's API child, spawning it on first call.

    If the child cannot become healthy within the supervisor's budget, returns
    503 + Retry-After so the caller can retry (same contract as a suspended
    container).
    """
    if not _AGENT_API_AVAILABLE:
        raise HTTPException(status_code=503, detail="agent_api supervisor unavailable")
    if not _HTTPX_AVAILABLE:
        raise HTTPException(status_code=503, detail="httpx unavailable in env-core")

    # Lazily spawn + health-check the child.
    healthy = await _agent_api_supervisor.ensure_running()
    if not healthy:
        return Response(
            content=json.dumps({"detail": "Agent API is starting", "error": _agent_api_supervisor.boot_error}),
            status_code=503,
            media_type="application/json",
            headers={"Retry-After": "2"},
        )

    _agent_api_supervisor.mark_activity()

    # Build forwarded headers (drop boundary headers, keep Content-Type etc).
    fwd_headers = {}
    for k, v in request.headers.items():
        if k.lower() in _AGENT_API_SKIP_HEADERS:
            continue
        fwd_headers[k] = v

    body = await request.body()
    target_url = f"{_AGENT_API_CHILD_BASE_URL}/{path}"
    # Forward the raw query string verbatim so repeated keys (?a=1&a=2) and
    # exact encoding survive. ``dict(request.query_params)`` would collapse
    # repeated keys to a single value; building the URL from the raw query
    # preserves the producer's full query surface.
    raw_query = request.url.query
    if raw_query:
        target_url = f"{target_url}?{raw_query}"

    try:
        client = _httpx.AsyncClient(timeout=60.0)
        upstream_req = client.build_request(
            request.method,
            target_url,
            headers=fwd_headers,
            content=body if body else None,
        )
        upstream = await client.send(upstream_req, stream=True)
    except Exception as e:
        logger.error("agent_api proxy to child failed: %s", e)
        raise HTTPException(status_code=502, detail=f"Agent API child error: {e}")

    resp_headers = {}
    for h in ("content-type", "cache-control", "content-length"):
        # The body is passed on decoded; a compressed response's Content-Length
        # counts the compressed bytes.
        if h == "content-length" and "content-encoding" in upstream.headers:
            continue
        if h in upstream.headers:
            resp_headers[h] = upstream.headers[h]

    async def _passthrough():
        try:
            # No chunk_size: it would hold live events back until it fills.
            async for chunk in upstream.aiter_bytes():
                # A live stream is API traffic: the idle reaper must not stop it.
                _agent_api_supervisor.mark_activity()
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(
        _passthrough(),
        status_code=upstream.status_code,
        headers=resp_headers,
    )


# ── Shell command execution endpoint ─────────────────────────────────────────


class _ExecRequest(_BaseModel):
    """Request body for /exec endpoint."""
    command: str
    timeout: int = 120
    # Optional extra env vars merged with os.environ before the subprocess
    # runs. Callers (e.g. the agent webhook service) use this to inject
    # WEBHOOK_PAYLOAD / WEBHOOK_HEADERS_JSON so scripts read from env vars
    # rather than string-interpolating untrusted payload bytes into the
    # command line.
    env: dict[str, str] | None = None
    # Optional text piped to the subprocess's stdin.
    stdin: str | None = None


class _ExecResponse(_BaseModel):
    """Response body for /exec endpoint."""
    exit_code: int
    stdout: str
    stderr: str


# Per-value size cap for extra env vars (100 KB). Prevents callers from
# abusing the subprocess environment to smuggle huge payloads.
_EXEC_ENV_VALUE_MAX_BYTES = 100 * 1024


@router.post("/exec", dependencies=[Depends(verify_auth_token)])
async def exec_command(request: _ExecRequest) -> _ExecResponse:
    """
    Execute a shell command inside the agent environment workspace.

    Used by the backend scheduler (script_trigger) and by agent webhook
    script triggers. The command runs in /app/workspace/ with the same
    permissions as the agent.

    Optional fields:
    - ``env``: extra env vars merged with ``os.environ.copy()`` (callers can
      still rely on PATH / HOME / etc. being present). Each value is capped
      at 100 KB.
    - ``stdin``: text piped to the subprocess's stdin.

    Returns exit_code, stdout, and stderr. Output is truncated to 10,000 chars each.
    Timeout defaults to 120 seconds (max 300 seconds).
    """
    _MAX_OUTPUT = 10_000
    timeout = min(request.timeout, 300)

    # Build subprocess env: start from current process env so PATH/HOME are
    # preserved, then overlay the caller-supplied values.
    proc_env: dict[str, str] | None = None
    if request.env is not None:
        proc_env = os.environ.copy()
        for key, value in request.env.items():
            if value is None:
                continue
            value_str = str(value)
            # Cap per-value size to avoid abuse
            if len(value_str.encode("utf-8", errors="replace")) > _EXEC_ENV_VALUE_MAX_BYTES:
                value_str = value_str.encode("utf-8", errors="replace")[:_EXEC_ENV_VALUE_MAX_BYTES].decode("utf-8", errors="replace")
            proc_env[str(key)] = value_str

    try:
        proc = await asyncio.create_subprocess_shell(
            request.command,
            stdin=asyncio.subprocess.PIPE if request.stdin is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd="/app/workspace",
            env=proc_env,
        )

        stdin_bytes: bytes | None = None
        if request.stdin is not None:
            stdin_bytes = request.stdin.encode("utf-8", errors="replace")

        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(input=stdin_bytes), timeout=timeout
            )
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.communicate()
            except Exception:
                pass
            return _ExecResponse(
                exit_code=-1,
                stdout="",
                stderr=f"Command timed out after {timeout} seconds",
            )

        stdout_str = stdout_bytes.decode("utf-8", errors="replace")
        stderr_str = stderr_bytes.decode("utf-8", errors="replace")

        if len(stdout_str) > _MAX_OUTPUT:
            stdout_str = stdout_str[:_MAX_OUTPUT] + "\n[output truncated]"
        if len(stderr_str) > _MAX_OUTPUT:
            stderr_str = stderr_str[:_MAX_OUTPUT] + "\n[output truncated]"

        return _ExecResponse(
            exit_code=proc.returncode if proc.returncode is not None else -1,
            stdout=stdout_str,
            stderr=stderr_str,
        )

    except Exception as e:
        logger.error(f"exec_command error: {e}", exc_info=True)
        return _ExecResponse(
            exit_code=-1,
            stdout="",
            stderr=f"Execution error: {str(e)}",
        )


# ── /run command streaming ────────────────────────────────────────────────────


class _StreamingExec:
    """Single shell-command execution driven by ``/command/stream``.

    Owns the subprocess, the stdout/stderr drain loop, and the deadline /
    truncation / interrupt bookkeeping. ``run()`` yields event dicts in the
    order the route emits them; the route wraps them in SSE frames.

    ``/command/interrupt/{exec_id}`` calls ``await kill()`` on the registered
    instance — that's the only externally-triggered termination path. Internal
    terminations (deadline expiry, output truncation) are decided inside
    ``run()`` and don't go through ``kill()``.
    """

    _SSE_HEARTBEAT_SECONDS = 1.0
    _POST_EOF_REAP_SECONDS = 5.0
    _TRUNCATION_KILL_GRACE_SECONDS = 1.0

    def __init__(
        self,
        exec_id: str,
        command: str,
        timeout: int,
        max_output_bytes: int,
    ) -> None:
        self.exec_id = exec_id
        self.command = command
        self.timeout = timeout
        self.max_output_bytes = max_output_bytes
        self._proc: asyncio.subprocess.Process | None = None

    async def kill(self) -> None:
        """SIGTERM, then SIGKILL after 2s if still alive. Idempotent; safe
        to call before the subprocess starts or after it has exited."""
        proc = self._proc
        if proc is None:
            return
        try:
            proc.terminate()
            await asyncio.sleep(2)
            if proc.returncode is None:
                proc.kill()
        except ProcessLookupError:
            pass  # already exited
        except Exception as exc:
            logger.warning(f"_StreamingExec.kill error for exec_id={self.exec_id}: {exc}")

    async def run(self) -> AsyncIterator[dict]:
        """Drive the command lifecycle. Yields one ``tool`` event, zero or more
        ``tool_result_delta`` events, then exactly one terminal event
        (``done``, ``interrupted``, or ``error``)."""
        import time as _time

        yield self._tool_event()

        start_time = _time.monotonic()
        exit_code = -1
        timed_out = False
        output_truncated = False

        try:
            self._proc = await asyncio.create_subprocess_shell(
                self.command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            async for event, status in self._drain_output(start_time):
                if event is not None:
                    yield event
                if status == "timed_out":
                    timed_out = True
                    break
                if status == "truncated":
                    output_truncated = True
                    break

            if timed_out:
                await self._kill_after_timeout()
            elif output_truncated:
                await self._kill_after_truncation()
                yield {"type": "interrupted", "exit_code": -1}
                return
            else:
                await self._reap_after_eof()

            assert self._proc is not None
            exit_code = self._proc.returncode if self._proc.returncode is not None else -1

        except Exception as exc:
            logger.error(f"command stream subprocess error: {exc}", exc_info=True)
            yield {
                "type": "error",
                "content": f"Failed to start command: {exc}",
                "error_type": "SubprocessError",
            }
            return

        finally:
            # Truncation path emitted its own ``interrupted`` terminal event
            # above and returned; no ``done`` should follow in that case.
            if not output_truncated:
                done_event: dict = {
                    "type": "done",
                    "exit_code": exit_code,
                    "duration_seconds": round(_time.monotonic() - start_time, 2),
                }
                if timed_out:
                    done_event["timed_out"] = True
                yield done_event

    # ── internals ────────────────────────────────────────────────────────────

    def _tool_event(self) -> dict:
        return {
            "type": "tool",
            "tool_name": "bash",
            "content": self.exec_id,
            "metadata": {
                "tool_id": self.exec_id,
                "tool_input": {"command": self.command},
                "synthesized": True,
            },
        }

    async def _drain_output(
        self, start_time: float
    ) -> AsyncIterator[tuple[dict | None, str | None]]:
        """Yield ``(event, status)`` pairs from the merged stdout/stderr stream.

        ``event`` is ``None`` when the pair carries only a status signal.
        ``status`` is one of: ``None`` (normal chunk, keep going),
        ``"truncated"`` (caller should stop the loop), or ``"timed_out"``
        (deadline expired). On clean EOF on both streams the generator
        returns without yielding a terminal pair — the caller proceeds to
        the reap step.
        """
        import time as _time

        assert self._proc is not None
        output_queue: asyncio.Queue = asyncio.Queue()

        async def _read_stream(stream, stream_name: str) -> None:
            while True:
                try:
                    chunk = await stream.read(4096)
                except Exception:
                    break
                if not chunk:
                    break
                await output_queue.put((stream_name, chunk.decode("utf-8", errors="replace")))
            await output_queue.put((stream_name, None))  # EOF sentinel

        read_stdout = asyncio.create_task(_read_stream(self._proc.stdout, "stdout"))
        read_stderr = asyncio.create_task(_read_stream(self._proc.stderr, "stderr"))

        deadline = _time.monotonic() + self.timeout
        seen_eof = 0
        total_bytes = 0

        try:
            while seen_eof < 2:
                remaining = deadline - _time.monotonic()
                if remaining <= 0:
                    yield None, "timed_out"
                    return
                try:
                    item = await asyncio.wait_for(
                        output_queue.get(),
                        timeout=min(remaining, self._SSE_HEARTBEAT_SECONDS),
                    )
                except asyncio.TimeoutError:
                    # 1s cap is a deadline-check heartbeat, not EOF — keep
                    # polling until the real timeout fires or streams close.
                    if _time.monotonic() >= deadline:
                        yield None, "timed_out"
                        return
                    continue

                stream_name, data = item
                if data is None:
                    seen_eof += 1
                    continue

                total_bytes += len(data.encode("utf-8"))
                if total_bytes > self.max_output_bytes:
                    yield {
                        "type": "tool_result_delta",
                        "content": f"\n[...output truncated at {self.max_output_bytes // 1024} KB]",
                        "metadata": {"tool_id": self.exec_id, "stream": "stderr"},
                    }, "truncated"
                    return

                yield {
                    "type": "tool_result_delta",
                    "content": data,
                    "metadata": {"tool_id": self.exec_id, "stream": stream_name},
                }, None
        finally:
            for task in (read_stdout, read_stderr):
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass

    async def _kill_after_timeout(self) -> None:
        assert self._proc is not None
        try:
            self._proc.kill()
            await self._proc.communicate()
        except Exception:
            pass

    async def _kill_after_truncation(self) -> None:
        assert self._proc is not None
        try:
            self._proc.terminate()
            await asyncio.sleep(self._TRUNCATION_KILL_GRACE_SECONDS)
            if self._proc.returncode is None:
                self._proc.kill()
            await self._proc.wait()
        except Exception:
            pass

    async def _reap_after_eof(self) -> None:
        """Wait briefly for the subprocess to exit after both streams hit EOF.
        If it survives past ``_POST_EOF_REAP_SECONDS``, kill it to prevent the
        orphan-subprocess pattern from the original bug report."""
        assert self._proc is not None
        if self._proc.returncode is not None:
            return
        try:
            await asyncio.wait_for(self._proc.wait(), timeout=self._POST_EOF_REAP_SECONDS)
        except asyncio.TimeoutError:
            logger.warning(
                f"command stream: subprocess still running "
                f"{self._POST_EOF_REAP_SECONDS}s after EOF, killing "
                f"(exec_id={self.exec_id})"
            )
            try:
                self._proc.kill()
                await self._proc.wait()
            except Exception:
                pass


# Registry of in-flight commands, keyed by exec_id. /command/interrupt looks
# up the streamer here and calls .kill() on it.
_active_execs: dict[str, _StreamingExec] = {}


@router.post("/command/stream", dependencies=[Depends(verify_auth_token)])
async def stream_command(request: CommandStreamRequest):
    """
    Stream a shell command execution via SSE.

    Called by the backend stream_command_via_agent_env method for /run:<name> commands.
    Emits a sequence of SSE events:
      1. tool event (bash invocation)
      2. tool_result_delta events (stdout/stderr chunks)
      3. done event (exit code, duration) — always emitted via try/finally

    Auth: Authorization: Bearer {AGENT_AUTH_TOKEN} (same as /chat/stream).
    """
    streamer = _StreamingExec(
        exec_id=request.exec_id,
        command=request.command,
        timeout=request.timeout,
        max_output_bytes=request.max_output_bytes,
    )
    _active_execs[request.exec_id] = streamer

    async def to_sse():
        try:
            async for event in streamer.run():
                if isinstance(event, dict):
                    event, _ = _redact_event(event)
                yield f"data: {json.dumps(event)}\n\n"
        finally:
            _active_execs.pop(request.exec_id, None)

    return StreamingResponse(to_sse(), media_type="text/event-stream")


@router.websocket("/sync/exec")
async def sync_exec_ws(websocket: WebSocket) -> None:
    """
    Internal WebSocket endpoint for Mutagen agent stdio tunneling.

    This endpoint is internal-only — reachable only from the platform backend
    over the internal Docker network. It spawns the mutagen-agent subprocess
    and pipes its stdin/stdout bidirectionally to the WebSocket connection.

    Protocol:
    1. Verify Authorization header matches AGENT_AUTH_TOKEN (same as HTTP routes).
    2. Accept connection.
    3. Read preamble frame: JSON {"remote_command": ["mutagen-agent", ...args]}.
    4. Spawn subprocess: mutagen-agent <args> with cwd=WORKSPACE_ROOT.
    5. Run concurrently:
       - Receive WS bytes → write to subprocess stdin
       - Read subprocess stdout → send as WS bytes
       - Subprocess stderr → logged (not sent to client)
    6. On WS close or process exit: kill subprocess (SIGTERM, then SIGKILL after 2s), close WS cleanly.
    """
    import json as _json

    WORKSPACE_ROOT = os.environ.get("WORKSPACE_ROOT", "/app/workspace")

    # Children spawned below inherit os.environ: give them the current token.
    export_to_environ()

    # ── Auth: verify AGENT_AUTH_TOKEN before accepting; a rejection closes
    # before accept(), so the client sees the upgrade refused with HTTP 403.
    close_code = _websocket_auth_close_code(websocket)
    if close_code is not None:
        await websocket.close(code=close_code)
        return

    await websocket.accept()
    logger.info("sync/exec: WebSocket accepted")

    # ── Read preamble ────────────────────────────────────────────────────────
    try:
        preamble_raw = await asyncio.wait_for(websocket.receive_bytes(), timeout=10.0)
        preamble = _json.loads(preamble_raw)
        remote_command = preamble.get("remote_command", [])
    except asyncio.TimeoutError:
        logger.warning("sync/exec: timed out waiting for preamble")
        await websocket.close(code=1008)
        return
    except Exception as e:
        logger.error(f"sync/exec: error reading preamble: {e}")
        await websocket.close(code=1008)
        return

    # Mutagen's OpenSSH transport passes the remote command as a single
    # shell-escaped string (e.g. ".mutagen/agents/0.18.1/mutagen-agent synchronizer ...").
    # Other ssh variants may pass it pre-split. Handle both.
    import shlex as _shlex
    if isinstance(remote_command, str):
        tokens = _shlex.split(remote_command)
    elif len(remote_command) == 1 and " " in remote_command[0]:
        tokens = _shlex.split(remote_command[0])
    else:
        tokens = list(remote_command)

    if not tokens:
        logger.warning("sync/exec: empty remote_command")
        await websocket.close(code=1008)
        return

    # Mutagen references the agent by a versioned path (.mutagen/agents/<ver>/mutagen-agent).
    # We always resolve to the PATH-installed binary and ignore the caller's path prefix.
    if not os.path.basename(tokens[0]).startswith("mutagen-agent"):
        logger.warning(f"sync/exec: unexpected preamble remote_command: {remote_command}")
        await websocket.close(code=1008)
        return

    args = tokens[1:]
    logger.info(f"sync/exec: spawning mutagen-agent with args={args}, cwd={WORKSPACE_ROOT}")

    # ── Spawn subprocess ─────────────────────────────────────────────────────
    try:
        proc = await asyncio.create_subprocess_exec(
            "mutagen-agent",
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=WORKSPACE_ROOT,
        )
    except FileNotFoundError:
        logger.error("sync/exec: mutagen-agent binary not found. Is it installed in the env image?")
        await websocket.close(code=1011)
        return
    except Exception as e:
        logger.error(f"sync/exec: failed to spawn mutagen-agent: {e}")
        await websocket.close(code=1011)
        return

    logger.info(f"sync/exec: mutagen-agent spawned (pid={proc.pid})")

    # ── Concurrent pump tasks ────────────────────────────────────────────────

    async def ws_to_stdin():
        """WebSocket → mutagen-agent stdin."""
        try:
            while True:
                data = await websocket.receive_bytes()
                proc.stdin.write(data)
                await proc.stdin.drain()
        except Exception:
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    async def stdout_to_ws():
        """mutagen-agent stdout → WebSocket."""
        try:
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                await websocket.send_bytes(chunk)
        except Exception:
            pass

    async def log_stderr():
        """mutagen-agent stderr → env-core log."""
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                logger.debug(f"mutagen-agent stderr: {line.decode(errors='replace').rstrip()}")
        except Exception:
            pass

    async def kill_proc_on_timeout(timeout: float = 2.0):
        """SIGTERM then SIGKILL with grace period."""
        try:
            proc.terminate()
            await asyncio.sleep(timeout)
            if proc.returncode is None:
                proc.kill()
        except ProcessLookupError:
            pass
        except Exception as e:
            logger.debug(f"sync/exec: error killing mutagen-agent: {e}")

    # Run all pumps concurrently; finish when any of them exits (proc exited or WS closed).
    # Each pump must be wrapped in its own Task — asyncio.gather() returns a _GatheringFuture,
    # and asyncio.create_task requires a coroutine, not a future.
    pump_tasks = [
        asyncio.create_task(ws_to_stdin()),
        asyncio.create_task(stdout_to_ws()),
        asyncio.create_task(log_stderr()),
    ]
    proc_wait_task = asyncio.create_task(proc.wait())

    try:
        done, pending = await asyncio.wait(
            [*pump_tasks, proc_wait_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
    except Exception as e:
        logger.debug(f"sync/exec: pump error: {e}")
    finally:
        for task in pump_tasks:
            if not task.done():
                task.cancel()
        if not proc_wait_task.done():
            proc_wait_task.cancel()
        if proc.returncode is None:
            await kill_proc_on_timeout()
        try:
            await websocket.close()
        except Exception:
            pass
        logger.info(f"sync/exec: session ended (pid={proc.pid}, returncode={proc.returncode})")


# ── Interactive PTY shell endpoint (web terminal) ─────────────────────────────


# Idle timeout for an interactive shell — auto-closes after this many seconds
# of no inbound keystrokes so a forgotten browser tab cannot orphan a shell.
ENV_TERMINAL_IDLE_TIMEOUT_SECONDS = int(
    os.getenv("ENV_TERMINAL_IDLE_TIMEOUT_SECONDS", "900")
)

# Clamp ranges for resize control frames (defensive — the backend also clamps).
_PTY_MIN_DIM = 1
_PTY_MAX_DIM = 500


@router.websocket("/shell/pty")
async def shell_pty_ws(websocket: WebSocket) -> None:
    """
    Internal WebSocket endpoint serving an interactive PTY shell.

    Internal-only — reachable only from the platform backend over the internal
    Docker network (the backend performs the user ownership + developer-role
    gate before opening this socket). Spawns ``bash -i`` (``sh`` fallback) in a
    pseudo-terminal rooted at the workspace and pumps stdio bidirectionally over
    the WebSocket as opaque bytes, plus a JSON control channel for window resize.

    Protocol:
    1. Verify Authorization header matches AGENT_AUTH_TOKEN (mirrors /sync/exec).
    2. accept().
    3. Optional preamble frame (text JSON): {"cols": N, "rows": M, "shell": "bash"}.
       Sent within 5s; if absent, defaults are used and the first inbound frame
       is treated as keystrokes.
    4. pty.openpty() → master/slave; spawn the shell with the slave as its
       controlling tty in a new session (start_new_session=True).
    5. Concurrent pumps:
         - pty → ws: loop.add_reader(master_fd) forwards bytes as WS binary.
         - ws → pty: binary frames → os.write(master_fd); text frames → JSON
           control ({"type":"resize","cols":N,"rows":M}) → TIOCSWINSZ.
         - idle watchdog: closes if no inbound keystrokes within the idle window.
    6. Teardown (either side ends / process exits): SIGTERM the process group,
       wait 2s, SIGKILL; close master fd; close WS.
    """
    import json as _json
    import pty

    # Children spawned below inherit os.environ: give them the current token.
    export_to_environ()

    # ── Auth: verify AGENT_AUTH_TOKEN before accepting; a rejection closes
    # before accept(), so the client sees the upgrade refused with HTTP 403.
    close_code = _websocket_auth_close_code(websocket)
    if close_code is not None:
        await websocket.close(code=close_code)
        return

    await websocket.accept()
    logger.info("shell/pty: WebSocket accepted")

    loop = asyncio.get_event_loop()

    # ── Optional preamble frame ──────────────────────────────────────────────
    init_cols, init_rows = 80, 24
    requested_shell = "bash"
    pending_first_input: bytes | None = None
    try:
        preamble_raw = await asyncio.wait_for(websocket.receive(), timeout=5.0)
        # Starlette WS message dict: prefer text (preamble) but tolerate bytes.
        if preamble_raw.get("text") is not None:
            try:
                preamble = _json.loads(preamble_raw["text"])
                init_cols = _clamp_pty_dim(preamble.get("cols"), 80)
                init_rows = _clamp_pty_dim(preamble.get("rows"), 24)
                if isinstance(preamble.get("shell"), str):
                    requested_shell = preamble["shell"]
            except (ValueError, TypeError):
                logger.warning("shell/pty: malformed preamble, using defaults")
        elif preamble_raw.get("bytes") is not None:
            # No preamble — first frame is already keystrokes; replay it later.
            pending_first_input = preamble_raw["bytes"]
        elif preamble_raw.get("type") == "websocket.disconnect":
            return
    except asyncio.TimeoutError:
        logger.debug("shell/pty: no preamble within 5s, using defaults")
    except Exception as e:
        logger.debug(f"shell/pty: error reading preamble: {e}")

    # ── Resolve shell: prefer bash, fall back to sh ──────────────────────────
    import shutil as _shutil

    shell_path = _shutil.which(requested_shell) or _shutil.which("bash") or _shutil.which("sh")
    if not shell_path:
        logger.error("shell/pty: no shell binary available (bash/sh both missing)")
        try:
            await websocket.send_text(_json.dumps({"type": "error", "message": "no shell available"}))
        except Exception:
            pass
        await websocket.close(code=1011)
        return

    # ── Open PTY + spawn shell ───────────────────────────────────────────────
    master_fd, slave_fd = pty.openpty()
    _set_pty_winsize(master_fd, init_rows, init_cols)

    try:
        proc = await asyncio.create_subprocess_exec(
            shell_path,
            "-i",
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            cwd="/app/workspace",
            env=os.environ.copy(),
            start_new_session=True,
        )
    except Exception as e:
        logger.error(f"shell/pty: failed to spawn shell {shell_path}: {e}")
        os.close(master_fd)
        os.close(slave_fd)
        await websocket.close(code=1011)
        return

    # The child holds its own copy of the slave fd; the parent no longer needs it.
    os.close(slave_fd)
    logger.info(f"shell/pty: spawned {shell_path} (pid={proc.pid}, cols={init_cols}, rows={init_rows})")

    # Make the master fd non-blocking for loop.add_reader reads.
    os.set_blocking(master_fd, False)

    closed = asyncio.Event()
    last_input_at = loop.time()
    # Ordered hand-off from the synchronous reader callback to a single async
    # sender — guarantees PTY output reaches the WS in read order even under
    # bursty TUI redraws (one drain task, never concurrent sends).
    #
    # Bounded so a chatty TUI cannot flood container memory: when the queue
    # fills we deregister the fd reader, which stops draining the kernel PTY
    # buffer and lets the shell's writes block naturally (backpressure). The
    # drain task re-registers the reader once it has drained below the mark.
    _PTY_OUT_QUEUE_MAXSIZE = 1000
    out_queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=_PTY_OUT_QUEUE_MAXSIZE)
    reader_registered = False

    def _add_reader() -> None:
        nonlocal reader_registered
        if reader_registered:
            return
        try:
            loop.add_reader(master_fd, _on_master_readable)
            reader_registered = True
        except Exception as e:
            logger.error(f"shell/pty: add_reader failed: {e}")
            closed.set()

    def _remove_reader() -> None:
        nonlocal reader_registered
        if not reader_registered:
            return
        try:
            loop.remove_reader(master_fd)
        except Exception:
            pass
        reader_registered = False

    def _on_master_readable() -> None:
        """Reader callback (sync): read PTY output and enqueue it in order.

        Pauses the reader (backpressure) when the bounded queue fills.
        """
        try:
            data = os.read(master_fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            # Slave closed (shell exited) — signal end-of-output.
            out_queue.put_nowait(None)
            return
        if not data:
            out_queue.put_nowait(None)
            return
        try:
            out_queue.put_nowait(data)
        except asyncio.QueueFull:
            # Consumer is behind — stop reading the PTY so the kernel buffer
            # backpressures the shell. The drain task re-adds the reader.
            _remove_reader()
            try:
                out_queue.put_nowait(data)
            except asyncio.QueueFull:
                # Lost the race with an empty slot; re-queue via the drain side
                # by dropping this read — extremely unlikely (single producer).
                pass
        if out_queue.full():
            _remove_reader()

    async def pty_to_ws() -> None:
        """Drain the output queue to the WebSocket as ordered binary frames."""
        try:
            while True:
                data = await out_queue.get()
                if data is None:
                    break
                await websocket.send_bytes(data)
                # Re-enable reading once we've drained the buffer (backpressure
                # release). Safe to call when already registered (no-op).
                if not reader_registered and not closed.is_set():
                    _add_reader()
        except Exception as e:
            logger.debug(f"shell/pty pty→ws pump ended: {e}")
        finally:
            closed.set()

    _add_reader()

    async def ws_to_pty() -> None:
        """WebSocket → PTY master fd (keystrokes) + resize control frames."""
        nonlocal last_input_at
        try:
            if pending_first_input is not None:
                last_input_at = loop.time()
                os.write(master_fd, pending_first_input)
            while not closed.is_set():
                message = await websocket.receive()
                msg_type = message.get("type")
                if msg_type == "websocket.disconnect":
                    break
                data = message.get("bytes")
                text = message.get("text")
                if data is not None:
                    last_input_at = loop.time()
                    try:
                        os.write(master_fd, data)
                    except OSError:
                        break
                elif text is not None:
                    # JSON control channel (resize). Not counted as keystroke
                    # activity so a resize-spamming client cannot keep an
                    # otherwise-idle shell warm.
                    try:
                        control = _json.loads(text)
                    except (ValueError, TypeError):
                        continue
                    if control.get("type") == "resize":
                        rows = _clamp_pty_dim(control.get("rows"), init_rows)
                        cols = _clamp_pty_dim(control.get("cols"), init_cols)
                        _set_pty_winsize(master_fd, rows, cols)
        except Exception as e:
            logger.debug(f"shell/pty ws→pty pump ended: {e}")
        finally:
            closed.set()

    async def idle_watchdog() -> None:
        """Close the shell after the idle window elapses with no keystrokes."""
        try:
            while not closed.is_set():
                idle_for = loop.time() - last_input_at
                remaining = ENV_TERMINAL_IDLE_TIMEOUT_SECONDS - idle_for
                if remaining <= 0:
                    logger.info(
                        f"shell/pty: idle timeout ({ENV_TERMINAL_IDLE_TIMEOUT_SECONDS}s), closing"
                    )
                    try:
                        await websocket.send_text(
                            _json.dumps({"type": "closed", "reason": "idle_timeout"})
                        )
                    except Exception:
                        pass
                    closed.set()
                    return
                # Wait until either the session closes or the next tick fires.
                # A tick (TimeoutError) just re-checks idle time on the next
                # iteration — never self-recurse (would grow the call stack
                # unbounded for long-lived terminals).
                try:
                    await asyncio.wait_for(closed.wait(), timeout=min(remaining, 30.0))
                except asyncio.TimeoutError:
                    continue
        except asyncio.CancelledError:
            pass

    async def proc_waiter() -> None:
        try:
            await proc.wait()
        except Exception:
            pass
        finally:
            closed.set()

    out_task = asyncio.create_task(pty_to_ws())
    in_task = asyncio.create_task(ws_to_pty())
    watchdog_task = asyncio.create_task(idle_watchdog())
    waiter_task = asyncio.create_task(proc_waiter())
    tasks = (out_task, in_task, watchdog_task, waiter_task)

    try:
        await closed.wait()
    finally:
        _remove_reader()

        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

        # SIGTERM the whole process group, escalate to SIGKILL after 2s.
        await _kill_pty_process_group(proc)

        try:
            os.close(master_fd)
        except OSError:
            pass

        try:
            await websocket.close()
        except Exception:
            pass

        logger.info(f"shell/pty: session ended (pid={proc.pid}, returncode={proc.returncode})")


def _clamp_pty_dim(value: Any, default: int) -> int:
    """Clamp a cols/rows value to the sane PTY range, falling back to default."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    if n < _PTY_MIN_DIM:
        return _PTY_MIN_DIM
    if n > _PTY_MAX_DIM:
        return _PTY_MAX_DIM
    return n


def _set_pty_winsize(master_fd: int, rows: int, cols: int) -> None:
    """Apply a window size to the PTY master via TIOCSWINSZ."""
    import fcntl
    import struct
    import termios

    try:
        winsize = struct.pack("HHHH", rows, cols, 0, 0)
        fcntl.ioctl(master_fd, termios.TIOCSWINSZ, winsize)
    except OSError as e:
        logger.debug(f"shell/pty: TIOCSWINSZ failed: {e}")


async def _kill_pty_process_group(proc: "asyncio.subprocess.Process") -> None:
    """SIGTERM the shell's process group, then SIGKILL after a 2s grace period."""
    import signal

    if proc.returncode is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
    except (ProcessLookupError, OSError):
        pgid = None

    try:
        if pgid is not None:
            os.killpg(pgid, signal.SIGTERM)
        else:
            proc.terminate()
        await asyncio.sleep(2)
        if proc.returncode is None:
            if pgid is not None:
                os.killpg(pgid, signal.SIGKILL)
            else:
                proc.kill()
            await proc.wait()
    except ProcessLookupError:
        pass
    except Exception as e:
        logger.debug(f"shell/pty: error killing process group: {e}")


@router.post("/command/interrupt/{exec_id}", dependencies=[Depends(verify_auth_token)])
async def interrupt_command(exec_id: str):
    """
    Interrupt a running command by exec_id.

    Sends SIGTERM first; if the process is still alive after 2 seconds, sends SIGKILL.
    Returns {"status": "ok"} in all cases (fire-and-forget on the caller's side).

    Auth: Authorization: Bearer {AGENT_AUTH_TOKEN}.
    """
    streamer = _active_execs.get(exec_id)
    if streamer is None:
        logger.info(f"interrupt_command: exec_id={exec_id} not found (may have already finished)")
        return {"status": "ok"}
    await streamer.kill()
    return {"status": "ok"}


# ── Dashboard components (kit protocol dashboards/1) ─────────────────────
# Mounted last so the router module is complete; the dashboards module stays
# free of routes.py imports (no cycle) and is testable on its own app.
from .dashboards_routes import router as dashboards_router  # noqa: E402

router.include_router(dashboards_router, dependencies=[Depends(verify_auth_token)])
