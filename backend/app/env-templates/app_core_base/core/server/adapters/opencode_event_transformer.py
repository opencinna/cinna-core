"""
OpenCode Event Transformer (OpenCode 2 over ACP)

Translates ACP ``session/update`` payloads from ``opencode acp`` into the
unified SDKEvent format used by all adapters. Stateful within one prompt run:
it buffers text per message, remembers each tool call's name, and emits one
TOOL_USE per call.

Raw event logging (controlled by DUMP_LLM_SESSION env var) records every
incoming update to a JSONL file for offline debugging and replay.

ACP ``sessionUpdate`` kinds handled (shapes watched on OpenCode 2.2.5):

    agent_message_chunk  {messageId, content{type:"text", text}}       → ASSISTANT
    agent_thought_chunk  {messageId, content{type:"text", text}}       → THINKING
    tool_call            {toolCallId, name, title, kind, status:"pending",
                          locations, rawInput}                         (remembered)
    tool_call_update     {toolCallId, status:"in_progress"|"completed"|"failed",
                          rawInput, content[{type:"content", content{type:"text"}}],
                          rawOutput{metadata, error}}                  → TOOL_USE / TOOL_RESULT
    plan                 {entries[{content, status, priority}]}        → TOOL_USE todowrite
    usage_update         {used, size, cost{amount, currency}}          (read by the adapter)
    available_commands_update, user_message_chunk, current_mode_update,
    config_option_update, session_info_update                          (ignored)

A ``tool_call`` arrives first with ``rawInput`` often empty; TOOL_USE is
emitted at the first ``in_progress`` (input known) or, failing that, at the
terminal update, so every call yields exactly one TOOL_USE before its result.

The ``question`` tool never surfaces here: OpenCode 2 asks through an inbound
``elicitation/create`` request, which the adapter turns into the question
events via :meth:`OpenCodeEventTransformer.question_events`.
"""

import json
import logging
import os
from pathlib import Path
from typing import Any, Optional

from .base import SDKEvent, SDKEventType
from .tool_name_registry import normalize_tool_input, normalize_tool_name
from ..sdk_utils import SessionEventLogger

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Metadata key contracts — shared between this transformer and the adapter.
# ---------------------------------------------------------------------------

# Set on the TOOL_USE(askuserquestion) and DONE events emitted for an
# `elicitation/create`. Value: the JSON-RPC id of the open elicitation request
# (stringified). The adapter keeps that request open; the NEXT user message for
# the session answers it instead of starting a new prompt.
OPENCODE_QUESTION_REQUEST_ID_KEY = "opencode_question_request_id"

# Tool-call input keys OpenCode adds itself and the UI has no use for.
_INJECTED_INPUT_KEYS = ("cwd",)

_TEXT_KINDS = {
    "agent_message_chunk": SDKEventType.ASSISTANT,
    "agent_thought_chunk": SDKEventType.THINKING,
}

# Naming a ``tool_call_update`` whose ``tool_call`` (and so its ``name``) was
# never seen. OpenCode 2.2.5 derives ``kind`` from the lowercased tool name
# (``bash``→``shell``, ``apply_patch``→``patch``): ``shell`` → execute,
# ``webfetch`` → fetch, ``edit``/``write``/``patch`` → edit, ``read`` → read,
# anything else (every ``<server>_<tool>`` MCP tool) → other/search. One MCP
# name still lands on a built-in kind: server ``apply`` + tool ``patch`` is
# ``apply_patch`` → edit, and nothing in the update marks it as MCP. So a kind
# names a built-in only when the update's ``title`` confirms it: on an
# in_progress/failed update OpenCode sets ``title`` to the tool name (to the
# command for shell; a child session prefixes ``"<child title>: "``).
# ``execute`` needs no confirmation: no ``<server>_<tool>`` name lowercases to
# ``shell``/``bash``. ``search`` is never mapped: OpenCode gives it to
# Context7's MCP tools. Unconfirmed → unknown (see _tool_events).
_EXECUTE_KIND_TOOL_NAME = "bash"
_KIND_BUILTIN_TITLES = {
    "read": ("read",),
    "edit": ("edit", "write"),
    "fetch": ("webfetch",),
}


def _kind_tool_name(kind: str, title: str) -> str:
    """Built-in name of an unseen call from its ``kind`` and ``title``, or ""."""
    if kind == "execute":
        return _EXECUTE_KIND_TOOL_NAME
    label = title.rsplit(": ", 1)[-1].strip().lower()
    return label if label in _KIND_BUILTIN_TITLES.get(kind, ()) else ""


# Name and metadata flag of a call whose tool cannot be told. The backend
# does not flag a call carrying the flag in ``tools_needing_approval``.
UNKNOWN_TOOL_NAME = "tool"
TOOL_NAME_UNKNOWN_META_KEY = "tool_name_unknown"

_IGNORED_KINDS = {
    "available_commands_update",
    "user_message_chunk",
    "current_mode_update",
    "config_option_update",
    "session_info_update",
    "usage_update",
}


def _content_text(content: Any) -> str:
    """Text of an ACP content block or of a tool call's ``content`` list."""
    if isinstance(content, dict):
        if content.get("type") == "text":
            return str(content.get("text") or "")
        inner = content.get("content")
        if inner is not None:
            return _content_text(inner)
        return ""
    if isinstance(content, list):
        return "".join(_content_text(item) for item in content)
    return ""


class OpenCodeEventTransformer:
    """
    Stateful translator from ACP ``session/update`` payloads to SDKEvents.

    Text buffering strategy (unchanged from the 1.x transformer, so the
    backend sees the same cadence): chunks accumulate per message; whenever
    the buffer holds a newline, everything up to the last newline is flushed
    as one event. The remainder is flushed when the stream switches to another
    message, thought, or tool call, and at the end of the prompt.
    """

    def __init__(self, workspace_dir: str, event_logger: Optional[SessionEventLogger] = None):
        # (kind, messageId) of the text currently buffered, and its text
        self._buffer_key: Optional[tuple[str, str]] = None
        self._buffer: str = ""
        # toolCallId -> {"name", "kind", "title", "input"}
        self._tool_calls: dict[str, dict] = {}
        # toolCallIds that already produced their TOOL_USE / TOOL_RESULT
        self._emitted_use: set[str] = set()
        self._emitted_result: set[str] = set()

        if event_logger is not None:
            self.event_logger = event_logger
            return
        dump_enabled = os.getenv("DUMP_LLM_SESSION", "false").lower() == "true"
        logs_dir = Path(workspace_dir) / "logs"
        self.event_logger = SessionEventLogger(
            logs_dir, prefix="opencode_session", enabled=dump_enabled,
        )

    def reset(self) -> None:
        """Clear state between prompt runs (not between sessions)."""
        self._buffer_key = None
        self._buffer = ""
        self._tool_calls.clear()
        self._emitted_use.clear()
        self._emitted_result.clear()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def translate(self, update: dict, session_id: str) -> list[SDKEvent]:
        """Translate one ``session/update`` ``update`` object into SDKEvents."""
        self.event_logger.log_recv(update)
        if not isinstance(update, dict):
            return []
        kind = update.get("sessionUpdate", "")

        if kind in _TEXT_KINDS:
            return self._handle_text(kind, update, session_id)
        if kind == "tool_call":
            return self._handle_tool_call(update, session_id)
        if kind == "tool_call_update":
            return self._handle_tool_call_update(update, session_id)
        if kind == "plan":
            return self._handle_plan(update, session_id)
        if kind in _IGNORED_KINDS:
            return []
        logger.debug("Unhandled ACP session update: %s", kind)
        return []

    def flush(self, session_id: str) -> list[SDKEvent]:
        """Flush buffered text (call before any terminal or question event)."""
        if not self._buffer or self._buffer_key is None:
            self._buffer_key, self._buffer = None, ""
            return []
        event_type = _TEXT_KINDS.get(self._buffer_key[0], SDKEventType.ASSISTANT)
        text, self._buffer, self._buffer_key = self._buffer, "", None
        return [SDKEvent(type=event_type, session_id=session_id, content=text)]

    def question_events(
        self,
        params: dict,
        request_id: Any,
        session_id: str,
    ) -> tuple[list[SDKEvent], list[dict]]:
        """TOOL_USE(askuserquestion) for an ``elicitation/create`` request.

        Returns ``(events, questions)``; ``questions`` is the normalized list
        (``question``, ``header``, ``options[{label, description}]``,
        ``multiSelect``), in the field order of the form (``q0``, ``q1``…), so
        the adapter can map the user's answer back onto the field names.
        """
        schema = params.get("requestedSchema") if isinstance(params.get("requestedSchema"), dict) else {}
        properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        questions: list[dict] = []
        for field_name, field in properties.items():
            if not isinstance(field, dict) or field_name.endswith("_custom"):
                continue
            options = []
            for option in field.get("oneOf") or (field.get("items") or {}).get("anyOf") or []:
                if isinstance(option, dict):
                    options.append({
                        "label": str(option.get("title") or option.get("const") or ""),
                        "description": str(option.get("description") or ""),
                    })
            questions.append({
                "question": str(field.get("description") or field.get("title") or ""),
                "header": str(field.get("title") or ""),
                "options": options,
                "multiSelect": field.get("type") == "array",
                "field": field_name,
            })

        tool_call_id = str(params.get("toolCallId") or "")
        if tool_call_id:
            self._emitted_use.add(tool_call_id)
        count = len(questions)
        preview = f"{count} question" if count == 1 else f"{count} questions"
        events = self.flush(session_id)
        events.append(SDKEvent(
            type=SDKEventType.TOOL_USE,
            session_id=session_id,
            tool_name="askuserquestion",
            content=f"Using tool: askuserquestion\n{preview}",
            metadata={
                "tool_call_id": tool_call_id,
                "tool_input": {
                    "questions": [
                        {key: value for key, value in q.items() if key != "field"}
                        for q in questions
                    ]
                },
                OPENCODE_QUESTION_REQUEST_ID_KEY: str(request_id),
            },
        ))
        return events, questions

    # ------------------------------------------------------------------
    # Handlers
    # ------------------------------------------------------------------

    def _handle_text(self, kind: str, update: dict, session_id: str) -> list[SDKEvent]:
        text = _content_text(update.get("content"))
        if not text:
            return []
        key = (kind, str(update.get("messageId") or ""))
        events: list[SDKEvent] = []
        if self._buffer_key is not None and self._buffer_key != key:
            events.extend(self.flush(session_id))
        self._buffer_key = key
        buffered = self._buffer + text
        last_newline = buffered.rfind("\n")
        if last_newline >= 0:
            self._buffer = buffered[last_newline + 1:]
            events.append(SDKEvent(
                type=_TEXT_KINDS[kind],
                session_id=session_id,
                content=buffered[: last_newline + 1],
            ))
        else:
            self._buffer = buffered
        return events

    def _remember_tool_call(self, update: dict) -> dict:
        call_id = str(update.get("toolCallId") or "")
        call = self._tool_calls.setdefault(call_id, {"name": "", "kind": "", "title": "", "input": {}})
        raw_name = update.get("name")
        if isinstance(raw_name, str) and raw_name:
            call["name"] = raw_name
        for key in ("kind", "title"):
            value = update.get(key)
            if isinstance(value, str) and value:
                call[key] = value
        raw_input = update.get("rawInput")
        if isinstance(raw_input, dict) and raw_input:
            call["input"] = raw_input
        if not call["name"]:
            # A tool_call_update for a call whose tool_call we never saw: name
            # it from its kind when the title confirms a built-in; otherwise it
            # stays unknown (see _tool_events).
            call["name"] = _kind_tool_name(call["kind"], call["title"])
        return call

    def _handle_tool_call(self, update: dict, session_id: str) -> list[SDKEvent]:
        call = self._remember_tool_call(update)
        events = self.flush(session_id)
        status = update.get("status")
        if status in ("in_progress", "completed", "failed"):
            events.extend(self._tool_events(str(update.get("toolCallId") or ""), call, update, session_id))
        return events

    def _handle_tool_call_update(self, update: dict, session_id: str) -> list[SDKEvent]:
        call_id = str(update.get("toolCallId") or "")
        call = self._remember_tool_call(update)
        events = self.flush(session_id)
        events.extend(self._tool_events(call_id, call, update, session_id))
        return events

    def _tool_events(self, call_id: str, call: dict, update: dict, session_id: str) -> list[SDKEvent]:
        status = update.get("status")
        if call_id in self._emitted_use and status not in ("completed", "failed"):
            return []
        if call["name"] == "question":
            # Asked through elicitation/create; its tool block comes from there.
            return []
        name_unknown = not call["name"]
        tool_name = (
            UNKNOWN_TOOL_NAME if name_unknown
            else normalize_tool_name(call["name"], sdk="opencode")
        )
        unknown_meta = {TOOL_NAME_UNKNOWN_META_KEY: True} if name_unknown else {}
        events: list[SDKEvent] = []
        if call_id not in self._emitted_use and status in ("in_progress", "completed", "failed"):
            self._emitted_use.add(call_id)
            raw_input = {k: v for k, v in (call["input"] or {}).items() if k not in _INJECTED_INPUT_KEYS}
            tool_input = normalize_tool_input(raw_input, sdk="opencode")
            try:
                input_str = json.dumps(tool_input, indent=2)
            except (TypeError, ValueError):
                input_str = str(tool_input)
            if len(input_str) > 200:
                input_str = input_str[:200] + "..."
            events.append(SDKEvent(
                type=SDKEventType.TOOL_USE,
                session_id=session_id,
                tool_name=tool_name,
                content=f"Using tool: {tool_name}\nInput: {input_str}",
                metadata={"tool_call_id": call_id, "tool_input": tool_input, **unknown_meta},
            ))
        if status in ("completed", "failed") and call_id not in self._emitted_result:
            self._emitted_result.add(call_id)
            output = _content_text(update.get("content"))
            raw_output = update.get("rawOutput") if isinstance(update.get("rawOutput"), dict) else {}
            if status == "completed":
                events.append(SDKEvent(
                    type=SDKEventType.TOOL_RESULT,
                    session_id=session_id,
                    content=output[:500],
                    metadata={"tool_call_id": call_id, "tool_name": tool_name},
                ))
            else:
                error = raw_output.get("error")
                if isinstance(error, dict):
                    error = error.get("message") or json.dumps(error)
                error_text = str(error or output or "Tool execution failed")
                events.append(SDKEvent(
                    type=SDKEventType.TOOL_RESULT,
                    session_id=session_id,
                    content=f"Error: {error_text[:500]}",
                    metadata={"tool_call_id": call_id, "tool_name": tool_name, "is_error": True},
                ))
        return events

    def _handle_plan(self, update: dict, session_id: str) -> list[SDKEvent]:
        """An ACP ``plan`` → TOOL_USE ``todowrite`` with Claude's ``todos`` shape.

        The backend keeps a session's todo progress from ``todowrite`` tool
        events (``tool_input.todos[{content, status}]``), so the plan rides the
        same path the 1.x ``todowrite`` tool did.
        """
        entries = update.get("entries") if isinstance(update.get("entries"), list) else []
        todos = [
            {"content": str(entry.get("content") or ""), "status": str(entry.get("status") or "pending")}
            for entry in entries
            if isinstance(entry, dict)
        ]
        if not todos:
            return []
        events = self.flush(session_id)
        events.append(SDKEvent(
            type=SDKEventType.TOOL_USE,
            session_id=session_id,
            tool_name="todowrite",
            content=f"Using tool: todowrite\n{len(todos)} item(s)",
            metadata={"tool_call_id": "", "tool_input": {"todos": todos}, "acp_update": "plan"},
        ))
        return events
