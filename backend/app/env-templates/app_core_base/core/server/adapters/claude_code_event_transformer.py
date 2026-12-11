"""
Claude Code Event Transformer

Translates raw Claude Agent SDK message objects into the unified SDKEvent format
used by all adapters. This module mirrors the OpenCodeEventTransformer pattern —
a dedicated stateful translator that normalizes SDK-specific events into the
common format consumed by the backend streaming pipeline.

Claude SDK message types (from claude_agent_sdk):

    SystemMessage          — SDK lifecycle events (init, etc.)
    AssistantMessage       — LLM responses containing content blocks:
        TextBlock          — assistant text content
        ThinkingBlock      — chain-of-thought (extended thinking)
        ToolUseBlock       — tool invocation (name, id, input)
        ToolResultBlock    — tool execution result
    ResultMessage          — session completion signal (subtype, duration, cost)
    UserMessage            — user messages (including interrupt notifications)
"""

import json
import logging
import time
from typing import Optional

from .base import SDKEvent, SDKEventType
from .tool_name_registry import MCP_TOOL_PREFIX, normalize_tool_name
from .usage_metadata import (
    ENGINE_CLAUDE_CODE,
    build_turn_metadata,
    claude_model_from_usage,
    usage_from_claude,
)
from .. import runtime_manifest

logger = logging.getLogger(__name__)


class ClaudeCodeEventTransformer:
    """
    Stateful translator from raw Claude Agent SDK messages to SDKEvent objects.

    Handles all Claude SDK message types and normalizes tool names to the
    unified lowercase convention via tool_name_registry.

    Usage:
        transformer = ClaudeCodeEventTransformer()
        transformer.begin_turn(configured_model="claude-sonnet-4-5")
        event = transformer.translate(message_obj, session_id)
        if event is not None:
            yield event

    Per-turn state (reset by :meth:`begin_turn`): the init frame's ``model``
    and ``claude_code_version``, the configured model and the turn's start,
    which feed the usage metadata every terminal event carries
    (``usage_metadata.build_turn_metadata``).
    """

    def __init__(self) -> None:
        self._configured_model: Optional[str] = None
        self._init_model: Optional[str] = None
        self._claude_code_version: Optional[str] = None
        self._turn_started_at: float = time.monotonic()

    def begin_turn(self, configured_model: Optional[str] = None) -> None:
        """Reset per-turn state; call once per message before translating."""
        self._configured_model = configured_model or None
        self._init_model = None
        self._claude_code_version = None
        self._turn_started_at = time.monotonic()

    def set_configured_model(self, model: Optional[str]) -> None:
        """The model core asked for (fallback when the CLI names none)."""
        self._configured_model = model or None

    @property
    def claude_code_version(self) -> Optional[str]:
        """The CLI version from this turn's init frame, else the image manifest."""
        return self._claude_code_version or runtime_manifest.manifest_value("claude_code_cli")

    def turn_metadata(self, result_message=None) -> dict:
        """§5 usage metadata for a terminal event.

        With a ``ResultMessage``: its usage, cost, duration and turn count. Without
        one (an exception path, a SIGKILL after interrupt): every usage key
        ``None``, the adapter's wall clock as the duration.
        """
        if result_message is None:
            return build_turn_metadata(
                engine=ENGINE_CLAUDE_CODE,
                model=self._init_model or self._configured_model,
                engine_version=self.claude_code_version,
                image_version=runtime_manifest.image_version(),
                duration_ms=int((time.monotonic() - self._turn_started_at) * 1000),
            )
        model = (
            claude_model_from_usage(getattr(result_message, "model_usage", None))
            or self._init_model
            or self._configured_model
        )
        return build_turn_metadata(
            engine=ENGINE_CLAUDE_CODE,
            usage=usage_from_claude(getattr(result_message, "usage", None)),
            cost_usd=getattr(result_message, "total_cost_usd", None),
            model=model,
            engine_version=self.claude_code_version,
            image_version=runtime_manifest.image_version(),
            duration_ms=getattr(result_message, "duration_ms", None),
            num_turns=getattr(result_message, "num_turns", None),
        )

    def translate(
        self,
        message_obj,
        session_id: str,
        interrupt_initiated: bool = False,
    ) -> Optional[SDKEvent]:
        """
        Translate a single Claude SDK message into an SDKEvent.

        Args:
            message_obj: Claude SDK message object (AssistantMessage, ResultMessage, etc.)
            session_id: Current session ID
            interrupt_initiated: Whether an interrupt was requested for this session

        Returns:
            SDKEvent or None to skip the message
        """
        from claude_agent_sdk import (
            AssistantMessage,
            TextBlock,
            ToolUseBlock,
            ToolResultBlock,
            ResultMessage,
            ThinkingBlock,
            SystemMessage,
            UserMessage,
        )

        # -- SystemMessage --------------------------------------------------
        if isinstance(message_obj, SystemMessage):
            return self._handle_system_message(message_obj, session_id)

        # -- AssistantMessage -----------------------------------------------
        if isinstance(message_obj, AssistantMessage):
            return self._handle_assistant_message(message_obj, session_id)

        # -- ResultMessage --------------------------------------------------
        if isinstance(message_obj, ResultMessage):
            return self._handle_result_message(message_obj, session_id, interrupt_initiated)

        # -- UserMessage (interrupt notifications) --------------------------
        if isinstance(message_obj, UserMessage):
            return self._handle_user_message(message_obj, session_id)

        logger.warning(f"Unknown message type: {type(message_obj)}")
        return None

    # ------------------------------------------------------------------
    # Message type handlers
    # ------------------------------------------------------------------

    def _handle_system_message(self, message_obj, session_id: str) -> Optional[SDKEvent]:
        """Handle SystemMessage — remember init's model/version, forward others."""
        if message_obj.subtype == "init":
            data = message_obj.data if isinstance(message_obj.data, dict) else {}
            if isinstance(data.get("model"), str):
                self._init_model = data["model"]
            if isinstance(data.get("claude_code_version"), str):
                self._claude_code_version = data["claude_code_version"]
            return None

        return SDKEvent(
            type=SDKEventType.SYSTEM,
            content=f"System: {message_obj.subtype}",
            session_id=session_id,
            metadata={"subtype": message_obj.subtype},
        )

    @staticmethod
    def _handle_assistant_message(message_obj, session_id: str) -> Optional[SDKEvent]:
        """
        Handle AssistantMessage — extract text, thinking, and tool use blocks.

        For ToolUseBlock, returns a TOOL_USE event immediately (first tool wins).
        For text/thinking, accumulates and returns as ASSISTANT or THINKING.
        Returns None (skip) when no visible content resulted — e.g. a message
        containing only an empty, signature-only ThinkingBlock — so the empty
        chunk stays confined to the raw agent-env session log (written before
        translation, unconditionally) and never reaches the backend's
        event_seq stream / DB persistence.

        Synthetic assistant messages (``model == "<synthetic>"``) are emitted by
        the Claude Code CLI itself — not the model — to surface error conditions
        such as "Invalid API key · Please run /login" or "Credit balance is too
        low". These are translated to ERROR events so they are handled as failures
        instead of being shown to the user as if the agent had replied.
        """
        from claude_agent_sdk import (
            TextBlock,
            ToolUseBlock,
            ToolResultBlock,
            ThinkingBlock,
        )

        if getattr(message_obj, "model", None) == "<synthetic>":
            text_parts = [
                block.text for block in message_obj.content
                if isinstance(block, TextBlock) and block.text
            ]
            error_text = _humanize_error_text("\n".join(text_parts))
            logger.warning(
                f"Synthetic assistant message treated as error: {error_text}"
            )
            return SDKEvent(
                type=SDKEventType.ERROR,
                content=error_text or "The agent runtime reported an error.",
                session_id=session_id,
                error_type="agent_runtime_error",
            )

        content_parts = []
        event_type = SDKEventType.ASSISTANT

        for block in message_obj.content:
            if isinstance(block, TextBlock):
                content_parts.append(block.text)

            elif isinstance(block, ThinkingBlock):
                # Some models (e.g. newer Sonnet) can emit a ThinkingBlock with
                # an empty `thinking` string but a valid `signature` — a
                # signature-only placeholder rather than visible reasoning.
                # Skip it so the UI doesn't render an empty lamp-icon block.
                if block.thinking:
                    event_type = SDKEventType.THINKING
                    content_parts.append(f"[Thinking] {block.thinking}")

            elif isinstance(block, ToolUseBlock):
                # Normalize tool name to unified lowercase convention
                unified_name = normalize_tool_name(block.name, sdk="claude-code")
                tool_input_str = _format_tool_input(block.input)

                metadata = {
                    "tool_id": block.id,
                    "tool_input": block.input,
                }
                if block.name.startswith(MCP_TOOL_PREFIX) and block.name != unified_name:
                    # What an approval must be stored under: the CLI matches
                    # allowed_tools case-sensitively.
                    metadata["native_tool_name"] = block.name

                return SDKEvent(
                    type=SDKEventType.TOOL_USE,
                    tool_name=unified_name,
                    content=f"Using tool: {unified_name}{tool_input_str}",
                    session_id=session_id,
                    metadata=metadata,
                )

            elif isinstance(block, ToolResultBlock):
                continue

        content = "\n".join(content_parts) if content_parts else ""

        if not content:
            # Nothing visible came out of this message (e.g. only an empty,
            # signature-only ThinkingBlock). The raw message was already
            # written to the agent-env session log by the caller before
            # translate() ran, so returning None here only suppresses the
            # backend-facing event_seq / DB / WebSocket path, not the log.
            return None

        metadata = {}
        if hasattr(message_obj, "model"):
            metadata["model"] = message_obj.model

        return SDKEvent(
            type=event_type,
            content=content,
            session_id=session_id,
            metadata=metadata,
        )

    def _handle_result_message(
        self, message_obj, session_id: str, interrupt_initiated: bool,
    ) -> SDKEvent:
        """Handle ResultMessage — emit INTERRUPTED, ERROR, or DONE.

        Every outcome carries the §5 usage metadata (the result reports usage
        on an interrupt and an error too), beside the keys it always had.

        Precedence matters:
        1. A user-initiated interrupt (``error_during_execution`` or a
           ``terminal_reason`` of ``aborted_*`` while an interrupt was
           requested) → INTERRUPTED.
        2. Otherwise, ``is_error`` true → ERROR. Claude Code reports API/result
           level failures (invalid/expired key, billing, max-turns) via
           ``is_error`` — sometimes even with ``subtype == "success"``. Without
           this branch the run is silently reported as a successful DONE.
        3. Otherwise → DONE.
        """
        metadata = {
            "subtype": message_obj.subtype,
            "duration_ms": message_obj.duration_ms,
            "is_error": message_obj.is_error,
            "num_turns": message_obj.num_turns,
            "total_cost_usd": message_obj.total_cost_usd,
            "session_id": message_obj.session_id,
            "terminal_reason": getattr(message_obj, "terminal_reason", None),
            "claude_code_version": self.claude_code_version,
            **self.turn_metadata(message_obj),
        }

        terminal_reason = getattr(message_obj, "terminal_reason", None) or ""
        is_interrupted = interrupt_initiated and (
            message_obj.subtype == "error_during_execution"
            or terminal_reason.startswith("aborted")
        )
        if is_interrupted:
            logger.info("Detected interrupted session from ResultMessage")
            return SDKEvent(
                type=SDKEventType.INTERRUPTED,
                content="Request interrupted by user",
                session_id=session_id,
                metadata=metadata,
            )

        if getattr(message_obj, "is_error", False):
            error_text = _extract_result_error_text(message_obj)
            logger.warning(
                f"ResultMessage reported error (subtype={message_obj.subtype}): {error_text}"
            )
            return SDKEvent(
                type=SDKEventType.ERROR,
                content=error_text,
                session_id=session_id,
                error_type=f"result_error:{message_obj.subtype}",
                metadata=metadata,
            )

        return SDKEvent(
            type=SDKEventType.DONE,
            content="",
            session_id=session_id,
            metadata=metadata,
        )

    @staticmethod
    def _handle_user_message(message_obj, session_id: str) -> Optional[SDKEvent]:
        """Handle UserMessage — forward interrupt notifications, skip others."""
        content_str = str(message_obj.content)
        if "[Request interrupted by user" in content_str:
            return SDKEvent(
                type=SDKEventType.SYSTEM,
                content="⚠️ Request interrupted by user",
                session_id=session_id,
                metadata={"interrupt_notification": True},
            )
        return None


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------

def _humanize_error_text(text: str) -> str:
    """Map raw Claude Code error strings to platform-appropriate guidance.

    The SDK's synthetic/result error text references CLI concepts (e.g.
    "Please run /login") that don't exist in this platform, so we surface
    clearer, actionable messages for the well-known cases and pass everything
    else through unchanged.
    """
    raw = (text or "").strip()
    lowered = raw.lower()

    if "invalid api key" in lowered or "please run /login" in lowered:
        return (
            "The AI provider rejected the request: the API key is invalid or "
            "expired. Update the environment's AI credential and try again."
        )
    if "credit balance is too low" in lowered:
        return (
            "The AI provider rejected the request: the account's credit "
            "balance is too low."
        )
    return raw


def _extract_result_error_text(message_obj) -> str:
    """Best-effort human-readable error text from an errored ResultMessage."""
    result_text = getattr(message_obj, "result", None)
    if result_text and str(result_text).strip():
        return _humanize_error_text(str(result_text))

    subtype = getattr(message_obj, "subtype", None) or "unknown_error"
    subtype_messages = {
        "error_max_turns": "The agent stopped: it reached the maximum number of turns.",
        "error_during_execution": "The agent stopped due to an error during execution.",
    }
    return subtype_messages.get(subtype, f"The agent run failed ({subtype}).")


def _format_tool_input(tool_input) -> str:
    """Format tool input for display, truncating to 200 chars."""
    if not tool_input:
        return ""
    try:
        input_json = json.dumps(tool_input, indent=2)
        if len(input_json) > 200:
            input_json = input_json[:200] + "..."
        return f"\nInput: {input_json}"
    except Exception:
        return f"\nInput: {str(tool_input)[:200]}"
