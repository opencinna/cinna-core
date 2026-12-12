"""
Claude Code SDK Adapter

This adapter handles all claude-code/* variants:
- claude-code/anthropic: Default Anthropic Claude
- claude-code/minimax: MiniMax M2 (Anthropic-compatible API)

The adapter orchestrates the Claude Agent SDK subprocess lifecycle —
session creation, message sending, interrupt handling, and cleanup.
Event translation is delegated to ClaudeCodeEventTransformer.
"""

import os
import logging
import asyncio
from typing import AsyncIterator, Optional
from pathlib import Path
from collections import deque

from .base import (
    BaseSDKAdapter,
    SDKEvent,
    SDKEventType,
    SDKConfig,
    AdapterRegistry,
)
from .claude_code_event_transformer import ClaudeCodeEventTransformer
from ..prompt_generator import PromptGenerator
from ..sdk_utils import SessionEventLogger, format_message_for_debug
from ..active_session_manager import active_session_manager
from ..agent_env_service import AgentEnvService
from .tool_name_registry import (
    is_user_approved_mcp_tool,
    names_reserved_mcp_server,
    normalize_tool_name,
)
from ..tools.cinna_api_requests_protocol import serves_agent_api
from ..tools.cinna_dashboards_protocol import verified_session_context

logger = logging.getLogger(__name__)

# Separate logger for CLI stderr
cli_stderr_logger = logging.getLogger(f"{__name__}.cli_stderr")

# Lock to serialize SDK sessions
_sdk_session_lock = asyncio.Lock()

# Global session tracking
_current_sdk_session_id: str | None = None
_backend_session_map: dict[str, str] = {}


def get_current_sdk_session_id() -> str | None:
    """Get the current SDK session ID."""
    return _current_sdk_session_id


def set_current_sdk_session_id(sdk_session_id: str) -> None:
    """Store the current SDK session ID globally."""
    global _current_sdk_session_id
    _current_sdk_session_id = sdk_session_id
    logger.info(f"Set current SDK session ID: {sdk_session_id}")


def clear_current_sdk_session_id() -> None:
    """Clear the current SDK session ID."""
    global _current_sdk_session_id
    _current_sdk_session_id = None
    logger.info("Cleared current SDK session ID")


def _asks_for_missing_approval(tool_name: str, context) -> bool:
    """Whether the CLI asks only because no rule allows the tool yet.

    Such an ask suggests the rule that would allow it. An ask by a hook, an
    ask rule or a tool that requires user interaction suggests nothing (CLI
    2.1.318) and isn't ours to answer.
    """
    if getattr(context, "decision_reason", None):
        return False
    return any(
        getattr(suggestion, "type", None) == "addRules"
        and getattr(suggestion, "behavior", None) == "allow"
        and any(
            getattr(rule, "tool_name", None) == tool_name
            and not getattr(rule, "rule_content", None)
            for rule in getattr(suggestion, "rules", None) or []
        )
        for suggestion in getattr(context, "suggestions", None) or []
    )


def cinna_toolsets_for_mode(
    mode: str,
    session_context: dict | None = None,
    has_agent_api: bool = False,
) -> tuple[str, ...]:
    """Which `cinna` toolsets the Claude Code binding registers in ``mode``.

    ``session_context`` must be the HMAC-verified one (None when unverified):
    a conversation whose context names a ``dashboard_id`` (a chat opened from
    a dashboard) also gets the dashboard tile tools, and one whose context
    carries ``messages_send: true`` (the backend allows this turn to prepare
    messages) gets ``messages_send``. Building mode serves the
    artifact and capability-discovery tools, plus the capability-request tools
    when the workspace serves a REST API (``has_agent_api``: the caller checks
    ``agent_api/`` exists). Pure, so tests can lift it.
    """
    if mode == "conversation":
        toolsets: tuple[str, ...] = ("tasks", "artifacts")
        if session_context and session_context.get("dashboard_id"):
            toolsets += ("dashboards",)
        if session_context and session_context.get("messages_send") is True:
            toolsets += ("messages",)
        return toolsets
    if mode == "building":
        if has_agent_api:
            return ("artifacts", "capabilities", "api_requests")
        return ("artifacts", "capabilities")
    return ()


def get_backend_session_id(sdk_session_id: str | None = None) -> str | None:
    """Get the backend session ID for a given SDK session ID."""
    if not sdk_session_id:
        sdk_session_id = get_current_sdk_session_id()
    if not sdk_session_id:
        return None
    return _backend_session_map.get(sdk_session_id)


def set_backend_session_id(sdk_session_id: str, backend_session_id: str) -> None:
    """Store the backend session ID for a given SDK session ID."""
    _backend_session_map[sdk_session_id] = backend_session_id
    logger.info(f"Mapped SDK session {sdk_session_id} -> backend session {backend_session_id}")


def clear_backend_session_id(sdk_session_id: str) -> None:
    """Remove the backend session ID mapping."""
    if sdk_session_id in _backend_session_map:
        del _backend_session_map[sdk_session_id]
        logger.info(f"Cleared backend session mapping for SDK session {sdk_session_id}")


class CLIStderrCapture:
    """Captures stderr output from the Claude CLI subprocess."""

    def __init__(self, max_lines: int = 100):
        self._buffer: deque[str] = deque(maxlen=max_lines)
        self._line_count = 0

    def __call__(self, line: str) -> None:
        """Callback invoked by SDK for each stderr line."""
        self._line_count += 1
        self._buffer.append(line)
        cli_stderr_logger.error(f"[Claude CLI] {line}")

    def get_recent_lines(self, count: int = 50) -> list[str]:
        """Get the most recent stderr lines."""
        lines = list(self._buffer)
        return lines[-count:] if len(lines) > count else lines

    def get_all_lines(self) -> list[str]:
        """Get all captured stderr lines."""
        return list(self._buffer)

    def get_summary(self) -> str:
        """Get a summary string of captured stderr for error messages."""
        lines = self.get_recent_lines(20)
        if not lines:
            return "No stderr output captured"

        summary = f"Last {len(lines)} stderr lines (total: {self._line_count}):\n"
        summary += "\n".join(f"  {line}" for line in lines)
        return summary

    @property
    def line_count(self) -> int:
        """Total number of stderr lines received."""
        return self._line_count


@AdapterRegistry.register
class ClaudeCodeAdapter(BaseSDKAdapter):
    """
    Claude Code SDK adapter for all claude-code/* variants.

    Supports:
    - claude-code/anthropic: Default Anthropic Claude
    - claude-code/minimax: MiniMax M2 (Anthropic-compatible API)
    """

    ADAPTER_TYPE = "claude-code"
    SUPPORTED_PROVIDERS = ["anthropic", "minimax"]

    def __init__(self, config: SDKConfig):
        super().__init__(config)

        # Initialize agent env service for plugin management
        self.agent_env_service = AgentEnvService(self.workspace_dir)

        # Initialize prompt generator (plugin skills come from the active plugins)
        self.prompt_generator = PromptGenerator(
            self.workspace_dir,
            supports_skills=self.SUPPORTS_SKILLS,
            active_plugins_for_mode=self.agent_env_service.get_active_plugins_for_mode,
        )

        # Initialize event logger (shared JSONL format, same as OpenCode)
        dump_llm_session = os.getenv("DUMP_LLM_SESSION", "false").lower() == "true"
        logs_dir = Path(self.workspace_dir) / "logs"
        self.event_logger = SessionEventLogger(
            logs_dir, prefix="claude_code_session", enabled=dump_llm_session,
        )

        # Event transformer — translates raw Claude SDK messages to SDKEvents
        self._event_transformer = ClaudeCodeEventTransformer()

    async def send_message_stream(
        self,
        message: str,
        session_id: Optional[str] = None,
        backend_session_id: Optional[str] = None,
        system_prompt: Optional[str] = None,
        mode: str = "conversation",
        session_state: Optional[dict] = None,
        skills_changed: bool = False,
        session_protocol: Optional[str] = None,
    ) -> AsyncIterator[SDKEvent]:
        """
        Send message to Claude SDK and stream responses as SDKEvents.

        Args:
            message: User message
            session_id: External SDK session ID to resume
            backend_session_id: Backend session ID for tracking
            system_prompt: Custom system prompt
            mode: "building" or "conversation"
            skills_changed: Accepted for interface parity and deliberately
                unused — each message spawns a fresh CLI subprocess, which
                rescans ~/.claude/skills on start, so a skill added between two
                messages is already in this message's index.

        Yields:
            SDKEvent objects. Every terminal event (DONE / ERROR / INTERRUPTED)
            carries the §5 usage metadata (``usage_metadata.build_turn_metadata``),
            with every usage key ``None`` when no ResultMessage arrived.
        """
        self._event_transformer.begin_turn()
        async for event in self._stream_turn(
            message, session_id, backend_session_id, system_prompt, mode, session_state,
        ):
            if event.type in (SDKEventType.DONE, SDKEventType.ERROR, SDKEventType.INTERRUPTED):
                if "engine" not in (event.metadata or {}):
                    event.metadata = {**(event.metadata or {}), **self._event_transformer.turn_metadata()}
            yield event

    async def _stream_turn(
        self,
        message: str,
        session_id: Optional[str],
        backend_session_id: Optional[str],
        system_prompt: Optional[str],
        mode: str,
        session_state: Optional[dict],
    ) -> AsyncIterator[SDKEvent]:
        async with _sdk_session_lock:
            logger.info(f"Acquired SDK session lock for message: {message[:50]}...")

            # Rotate log file for new sessions so each session gets its own file
            if not session_id:
                self.event_logger.rotate()

            self.event_logger.log_send("query", {
                "session_id": session_id,
                "message": message,
                "mode": mode,
            })

            try:
                # Import SDK
                from claude_agent_sdk import (
                    ClaudeSDKClient,
                    ClaudeAgentOptions,
                    ResultMessage,
                    create_sdk_mcp_server,
                    PermissionResultAllow,
                    PermissionResultDeny,
                )

                # Get user-approved allowed tools: one snapshot for this turn.
                # Never a core server's: the adapter adds those itself, and
                # another server may be spelled like one (``mcp__Cinna__x``).
                user_allowed_tools = [
                    tool for tool in self.agent_env_service.get_allowed_tools()
                    if not names_reserved_mcp_server(tool)
                ]
                logger.info(f"User-approved allowed tools: {user_allowed_tools}")
                approved_tools = frozenset(user_allowed_tools)
                # The session's real tool names, as the CLI reports them (its
                # init message, then each permission request).
                session_tool_names: set[str] = set()

                # AskUserQuestion's checkPermissions() always returns
                # behavior="ask" (it's how the interactive CLI intercepts the
                # call to render its multi-choice UI and merge the answers
                # into updated_input) — it is never covered by allowed_tools
                # or permission_mode. Headless here means there's no TTY to
                # answer it, so without this callback the CLI's control
                # request errors out ("canUseTool callback is not provided")
                # and the CLI reports that as a generic denied tool_result
                # using its own permission prompt text ("Answer questions?")
                # as the content — confusing the model into retrying or
                # apologizing instead of just ending its turn. We already
                # relay the user's next chat message as the answer at the
                # application layer (see MessageService), so deny cleanly
                # with an explicit instruction instead.
                async def can_use_tool(tool_name, tool_input, context):
                    if tool_name == "AskUserQuestion":
                        return PermissionResultDeny(
                            message=(
                                "The questions were shown to the user; they will reply "
                                "in a separate message. Do not retry or rephrase the "
                                "questions — end your turn now."
                            ),
                            interrupt=False,
                        )
                    # An MCP tool the user approved, stored in lowercase: the
                    # CLI matches allowed_tools case-sensitively, so a tool
                    # with capitals still asks, under its real name. Only
                    # that ask is answered: an exact approval is settled
                    # CLI-side, so an ask about one has another reason.
                    session_tool_names.add(tool_name)
                    if (
                        tool_name not in approved_tools
                        and _asks_for_missing_approval(tool_name, context)
                        and is_user_approved_mcp_tool(
                            tool_name, approved_tools, session_tool_names
                        )
                    ):
                        return PermissionResultAllow()
                    # Every other tool we actually want to run is already
                    # pre-approved via allowed_tools/permission_mode and is
                    # resolved CLI-side without ever reaching this callback.
                    # Reaching here means some other tool (e.g. ExitPlanMode,
                    # which always requires interactive "ask" approval)
                    # needs a real answer we can't provide headlessly — deny
                    # by default rather than silently granting it.
                    return PermissionResultDeny(
                        message=(
                            f"{tool_name} requires interactive approval, which is "
                            "not available in this environment."
                        ),
                    )

                # Build pre-allowed tools — PascalCase is required by the Claude
                # SDK config. Normalized to lowercase at tools_init emission.
                # `Skill` invokes an agent skill projected into
                # ~/.claude/skills (see skills_projection). Pre-allowed because
                # a skill's body is content the owner authored or installed
                # through the plugin pipeline — the tools that body then asks
                # for are still gated by can_use_tool and allowed_tools.
                pre_allowed_tools = [
                    "Read", "Edit", "Glob", "Grep", "Bash", "Write",
                    "WebFetch", "WebSearch", "TodoWrite", "Skill"
                ]

                # Merge tools
                all_allowed_tools = list(set(pre_allowed_tools + user_allowed_tools))
                logger.info(f"Merged allowed tools: {len(all_allowed_tools)} tools")

                # Create stderr capture
                stderr_capture = CLIStderrCapture(max_lines=200)

                # Build options
                options = ClaudeAgentOptions(
                    allowed_tools=all_allowed_tools,
                    permission_mode=self.permission_mode,
                    cwd=self.workspace_dir,
                    stderr=stderr_capture,
                    setting_sources=["user", "project", "local"],  # Load all settings
                    can_use_tool=can_use_tool,
                )

                # Check for SDK settings file (MiniMax, etc.)
                settings_file_name = "building_settings.json" if mode == "building" else "conversation_settings.json"
                settings_file_path = Path("/app/core/.claude") / settings_file_name
                if settings_file_path.exists():
                    options.settings = str(settings_file_path)
                    logger.info(f"Using SDK settings file: {settings_file_path}")

                # Add custom tools for building mode
                if mode == "building":
                    try:
                        from ..tools.knowledge_query import query_integration_knowledge

                        knowledge_server = create_sdk_mcp_server(
                            name="knowledge",
                            version="1.0.0",
                            tools=[query_integration_knowledge]
                        )
                        options.mcp_servers = {"knowledge": knowledge_server}
                        options.allowed_tools.append("mcp__knowledge__query_integration_knowledge")
                        logger.info("Added knowledge query tool for building mode")
                    except ImportError as e:
                        logger.warning(f"Could not import knowledge query tool: {e}")
                    except Exception as e:
                        logger.warning(f"Could not setup knowledge query tool: {e}")

                # The `cinna` server (tools and schemas from
                # core/protocols/*.schema.json): conversation mode serves the
                # Cinna Task Protocol and artifacts_publish, building mode
                # artifacts_publish only (agents assemble reports and sites
                # while building; a publish is private to the owner). Replaces the
                # former `agent_task` server; its names stay pre-approved only.
                # A conversation opened from a dashboard (verified
                # session_context.dashboard_id) adds the tile tools; building
                # mode in an agent that serves a REST API adds api_requests_*.
                # A conversation the backend lets prepare messages (verified
                # session_context.messages_send) adds messages_send.
                verified_context = verified_session_context(session_state)
                cinna_toolsets = cinna_toolsets_for_mode(
                    mode, verified_context, has_agent_api=serves_agent_api(),
                )
                if cinna_toolsets:
                    try:
                        from ..tools.cinna_tasks_claude import build_cinna_server

                        cinna_server, cinna_tool_names = build_cinna_server(
                            cinna_toolsets, session_context=verified_context,
                        )
                        if options.mcp_servers:
                            options.mcp_servers["cinna"] = cinna_server
                        else:
                            options.mcp_servers = {"cinna": cinna_server}
                        options.allowed_tools.extend(cinna_tool_names)
                        logger.info(
                            "Added cinna tools (%s) for %s mode",
                            ", ".join(cinna_tool_names), mode,
                        )
                    except ImportError as e:
                        logger.warning(f"Could not import cinna tools: {e}")
                    except Exception as e:
                        logger.warning(f"Could not setup cinna tools: {e}")

                # Load plugins for current mode
                try:
                    active_plugins = await asyncio.to_thread(
                        self.agent_env_service.get_active_plugins_for_mode, mode
                    )
                    plugins = self._loadable_plugins(active_plugins)
                    if plugins:
                        options.plugins = plugins
                        logger.info(f"Loaded {len(plugins)} plugins for {mode} mode")
                except Exception as e:
                    logger.warning(f"Could not load plugins: {e}")

                # Merge credential-derived MCP-provider servers (RD-5). Each is
                # a remote http/sse MCP server keyed cinna_mcp_<credential_id>,
                # so it never collides with the knowledge / cinna SDK
                # servers above. The bearer token (if any) rides in headers — the
                # only place an mcp_provider token reaches the container.
                try:
                    user_mcp = self.agent_env_service.get_user_mcp_servers_for_mode(
                        mode, engine="claude_code"
                    )
                    if user_mcp:
                        if options.mcp_servers:
                            options.mcp_servers.update(user_mcp)
                        else:
                            options.mcp_servers = dict(user_mcp)
                        # Allow the agent to call every tool these servers expose.
                        for server_key in user_mcp:
                            options.allowed_tools.append(f"mcp__{server_key}")
                        logger.info(
                            f"Merged {len(user_mcp)} MCP-provider server(s) "
                            f"for {mode} mode"
                        )
                except Exception as e:
                    logger.warning(f"Could not load MCP-provider servers: {e}")

                # Set model from the per-mode MODEL_<MODE> env var, which the
                # backend computes from the central model catalog (honoring any
                # model_override_*). For claude-code/anthropic with no override
                # this is a tier word (haiku/sonnet) the CLI auto-resolves; for
                # minimax or an explicit override it's a concrete model id.
                #
                # Fallbacks when the env var is unset (e.g. an old environment
                # generated before this var existed):
                #   - conversation: fall back to "haiku" (prior behavior)
                #   - building: leave unset so the SDK uses its default
                model_env_var = f"MODEL_{mode.upper()}"
                model_value = (os.getenv(model_env_var) or "").strip()
                if model_value:
                    options.model = model_value
                    logger.info(f"Using model '{model_value}' for {mode} mode (from {model_env_var})")
                elif mode == "conversation":
                    options.model = "haiku"
                    logger.info("Using fallback Haiku model for conversation mode (no MODEL_CONVERSATION set)")
                else:
                    logger.info("No MODEL_BUILDING set; using SDK default model for building mode")

                # Set system prompt
                if system_prompt:
                    options.system_prompt = system_prompt
                    logger.info("Using explicit system_prompt override")
                else:
                    try:
                        options.system_prompt = await asyncio.to_thread(
                            self.prompt_generator.generate_prompt,
                            mode, session_state=session_state,
                        )
                        logger.info(f"Generated system prompt for mode: {mode}")
                    except ValueError as e:
                        yield SDKEvent(
                            type=SDKEventType.ERROR,
                            content=str(e),
                            error_type="ValueError",
                        )
                        return

                # Set resume parameter
                if session_id:
                    logger.info(f"Creating SDK client to resume session: {session_id}")
                    options.resume = session_id
                else:
                    logger.info("Creating new SDK client session")

                self._event_transformer.set_configured_model(getattr(options, "model", None))

                # Create client and connect
                client = ClaudeSDKClient(options=options)
                await client.connect()

                current_session_id = session_id

                # Register session for interrupt support
                if current_session_id:
                    await active_session_manager.register_session(current_session_id, client)
                    set_current_sdk_session_id(current_session_id)
                    logger.info(f"Registered session {current_session_id} for interrupt support")

                    if backend_session_id:
                        set_backend_session_id(current_session_id, backend_session_id)

                pending_backend_session_id = backend_session_id if not current_session_id else None

                # Emit session_created for new sessions
                if not session_id:
                    yield SDKEvent(
                        type=SDKEventType.SESSION_CREATED,
                        session_id=None,
                        content="",
                    )

                # Emit tools_init event with unified lowercase tool names
                unified_tools = [
                    normalize_tool_name(t, sdk="claude-code")
                    for t in (options.allowed_tools or [])
                ]
                yield SDKEvent(
                    type=SDKEventType.SYSTEM,
                    subtype="tools_init",
                    content="",
                    data={"tools": unified_tools},
                )

                # Send the message
                logger.info(f"Sending query to SDK client: {message[:50]}...")
                try:
                    await client.query(message)
                    logger.info("Query sent successfully")
                except Exception as e:
                    error_msg = str(e)
                    if "No conversation found" in error_msg or "Cannot write to terminated process" in error_msg:
                        logger.warning(f"Session {current_session_id} appears corrupted")
                        if stderr_capture.line_count > 0:
                            logger.warning(f"CLI stderr:\n{stderr_capture.get_summary()}")

                        try:
                            await client.disconnect()
                        except Exception:
                            pass

                        if current_session_id:
                            await active_session_manager.unregister_session(current_session_id)

                        yield SDKEvent(
                            type=SDKEventType.ERROR,
                            content="Previous session was corrupted. Please send your message again.",
                            error_type="CorruptedSession",
                            session_corrupted=True,
                            stderr_lines=stderr_capture.get_recent_lines(10),
                        )
                        return

                    logger.error(f"Error sending query: {e}", exc_info=True)
                    raise

                # Stream responses
                logger.info("Starting to iterate over receive_messages()...")
                message_count = 0
                interrupt_initiated = False
                interrupt_event_yielded = False

                try:
                    async for message_obj in client.receive_messages():
                        message_count += 1
                        session_tool_names.update(self._init_tool_names(message_obj))

                        # Extract session_id if not yet captured
                        if not current_session_id:
                            extracted_session_id = self._extract_session_id(message_obj)
                            if extracted_session_id:
                                current_session_id = extracted_session_id
                                logger.info(f"✅ Captured session_id: {current_session_id}")

                                await active_session_manager.register_session(current_session_id, client)
                                set_current_sdk_session_id(current_session_id)

                                if pending_backend_session_id:
                                    set_backend_session_id(current_session_id, pending_backend_session_id)

                                yield SDKEvent(
                                    type=SDKEventType.SESSION_CREATED,
                                    session_id=current_session_id,
                                    content="",
                                )

                        # Check for interrupt requests
                        if current_session_id and not interrupt_initiated:
                            if await active_session_manager.check_interrupt_requested(current_session_id):
                                logger.info(f"Interrupt detected for session {current_session_id}")
                                try:
                                    await client.interrupt()
                                    interrupt_initiated = True
                                    logger.info("SDK interrupt() called successfully")
                                except Exception as e:
                                    logger.error(f"Failed to interrupt: {e}", exc_info=True)
                                    yield SDKEvent(
                                        type=SDKEventType.ERROR,
                                        content=f"Failed to interrupt session: {str(e)}",
                                        error_type="InterruptError",
                                        session_id=current_session_id,
                                    )
                                    break

                        # Log message as JSONL recv event
                        self.event_logger.log_recv({
                            "type": type(message_obj).__name__,
                            "data": format_message_for_debug(message_obj),
                        })

                        # Translate message via event transformer
                        event = self._event_transformer.translate(
                            message_obj, current_session_id, interrupt_initiated
                        )

                        if event is not None:
                            yield event

                        # Stop at ResultMessage
                        if isinstance(message_obj, ResultMessage):
                            logger.info("Received ResultMessage, stopping")
                            break

                    logger.info(f"Finished. Total messages: {message_count}")
                    self.event_logger.log_send("session_complete", {
                        "session_id": current_session_id,
                        "message_count": message_count,
                    })

                except Exception as e:
                    error_msg = str(e)
                    if "exit code -9" in error_msg or "exit code: -9" in error_msg:
                        if interrupt_initiated:
                            logger.info("Expected exit code -9 after interrupt()")
                            if not interrupt_event_yielded:
                                yield SDKEvent(
                                    type=SDKEventType.INTERRUPTED,
                                    content="Message interrupted by user",
                                    session_id=current_session_id,
                                )
                                interrupt_event_yielded = True
                        else:
                            logger.error(f"Session died with SIGKILL")
                            logger.error(f"CLI stderr:\n{stderr_capture.get_summary()}")
                            yield SDKEvent(
                                type=SDKEventType.ERROR,
                                content="Session was corrupted. Please try again.",
                                error_type="CorruptedSession",
                                session_corrupted=True,
                                stderr_lines=stderr_capture.get_recent_lines(10),
                            )
                    else:
                        logger.error(f"Error during receive_messages: {e}", exc_info=True)
                        if stderr_capture.line_count > 0:
                            logger.error(f"CLI stderr:\n{stderr_capture.get_summary()}")
                        raise

                finally:
                    # Cleanup
                    if current_session_id:
                        await active_session_manager.unregister_session(current_session_id)
                        clear_backend_session_id(current_session_id)

                    clear_current_sdk_session_id()

                    try:
                        await client.disconnect()
                        logger.info("SDK client disconnected")
                    except Exception as e:
                        logger.error(f"Error disconnecting: {e}", exc_info=True)

            except ImportError as e:
                logger.error(f"Claude SDK not available: {e}")
                yield SDKEvent(
                    type=SDKEventType.ERROR,
                    content="Claude Code SDK is not installed",
                    error_type="ImportError",
                )

            except Exception as e:
                logger.error(f"SDK error: {type(e).__name__}: {e}", exc_info=True)
                if 'stderr_capture' in locals() and stderr_capture.line_count > 0:
                    logger.error(f"CLI stderr:\n{stderr_capture.get_summary()}")
                yield SDKEvent(
                    type=SDKEventType.ERROR,
                    content=f"SDK error: {str(e)}",
                    error_type=type(e).__name__,
                    stderr_lines=stderr_capture.get_recent_lines(10) if 'stderr_capture' in locals() else [],
                )

    async def interrupt_session(self, session_id: str) -> bool:
        """Interrupt an active session."""
        return await active_session_manager.request_interrupt(session_id)

    def _loadable_plugins(self, active_plugins: list[dict]) -> list[dict]:
        """The ``options.plugins`` entries for ``active_plugins``.

        A plugin that declares an MCP server under a name reserved for core's
        own servers (``tool_name_registry.RESERVED_MCP_SERVER_NAMES``) is not
        loaded: Claude Code reads the plugin's ``.mcp.json`` itself, so the
        one server cannot be dropped the way OpenCode's config builder drops
        it. The backend refuses such a plugin at install; this is the
        defense in depth for one that reached the environment another way.
        """
        plugins: list[dict] = []
        for plugin in active_plugins or []:
            path = plugin.get("path")
            if not path:
                continue
            reserved = self.agent_env_service.reserved_plugin_mcp_server_names(Path(path))
            if reserved:
                logger.warning(
                    "Plugin %s not loaded: it declares MCP server(s) %s, "
                    "reserved for core's own servers",
                    plugin.get("plugin_name") or Path(path).name,
                    ", ".join(reserved),
                )
                continue
            plugins.append({"type": "local", "path": path})
        return plugins

    @staticmethod
    def _init_tool_names(message_obj) -> list[str]:
        """The tool names the CLI's init message lists; empty for any other."""
        if getattr(message_obj, "subtype", None) != "init":
            return []
        data = getattr(message_obj, "data", None)
        tools = data.get("tools") if isinstance(data, dict) else None
        if not isinstance(tools, list):
            return []
        return [name for name in tools if isinstance(name, str)]

    def _extract_session_id(self, message_obj) -> Optional[str]:
        """Extract session_id from SDK message object."""
        extracted_session_id = None

        # Try data.session_id
        if hasattr(message_obj, 'data'):
            data = message_obj.data
            if hasattr(data, 'session_id'):
                extracted_session_id = data.session_id
            elif isinstance(data, dict) and data.get('session_id'):
                extracted_session_id = data['session_id']

        # Try session_id attribute
        elif hasattr(message_obj, 'session_id'):
            extracted_session_id = message_obj.session_id

        return extracted_session_id
