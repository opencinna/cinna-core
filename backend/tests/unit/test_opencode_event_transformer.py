"""
Unit tests for OpenCodeEventTransformer (OpenCode 2 over ACP).

The transformer turns the ``update`` object of ACP ``session/update``
notifications from ``opencode acp`` into the unified SDKEvent stream. The
fixtures below follow the shapes watched on OpenCode 2.2.5 (see the
transformer's module docstring): text and thought chunks, the tool lifecycle
(``tool_call`` → ``tool_call_update`` in_progress → completed / failed),
``plan`` entries, and the updates that carry no event (``usage_update`` …).

The question tool is covered in ``test_opencode_question_answers.py``; the
adapter's gating of updates by session and process generation in
``test_opencode_session_filter.py``; the adapter end to end over a fake
``opencode acp`` in ``test_opencode_acp_client.py``.

Run: docker compose exec backend python -m pytest tests/unit/test_opencode_event_transformer.py -q
"""

import json

import pytest

# sys.path setup is handled by tests/unit/conftest.py
from core.server.adapters.base import SDKEventType
from core.server.adapters.opencode_event_transformer import OpenCodeEventTransformer

SESSION_ID = "ses_test_session_001"


@pytest.fixture
def transformer(tmp_path, monkeypatch):
    monkeypatch.delenv("DUMP_LLM_SESSION", raising=False)
    return OpenCodeEventTransformer(str(tmp_path))


# ---------------------------------------------------------------------------
# ACP update builders (OpenCode 2.2.5 shapes)
# ---------------------------------------------------------------------------

def _text(chunk: str, message_id: str = "msg_1") -> dict:
    return {
        "sessionUpdate": "agent_message_chunk",
        "messageId": message_id,
        "content": {"type": "text", "text": chunk},
    }


def _thought(chunk: str, message_id: str = "msg_1") -> dict:
    return {
        "sessionUpdate": "agent_thought_chunk",
        "messageId": message_id,
        "content": {"type": "text", "text": chunk},
    }


def _tool_call(call_id: str, name: str, *, raw_input: dict | None = None, title: str = "", kind: str = "other") -> dict:
    return {
        "sessionUpdate": "tool_call",
        "toolCallId": call_id,
        "name": name,
        "title": title or name,
        "kind": kind,
        "status": "pending",
        "locations": [],
        "rawInput": raw_input or {},
    }


def _tool_update(call_id: str, status: str, *, raw_input: dict | None = None, output: str | None = None, raw_output: dict | None = None) -> dict:
    update = {"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": status}
    if raw_input is not None:
        update["rawInput"] = raw_input
    if output is not None:
        update["content"] = [{"type": "content", "content": {"type": "text", "text": output}}]
    if raw_output is not None:
        update["rawOutput"] = raw_output
    return update


def _run(transformer, updates: list[dict]) -> list:
    events = []
    for update in updates:
        events.extend(transformer.translate(update, SESSION_ID))
    events.extend(transformer.flush(SESSION_ID))
    return events


# ===========================================================================
# Text and thoughts
# ===========================================================================

class TestTextStreaming:
    def test_chunks_buffer_until_a_newline(self, transformer):
        assert transformer.translate(_text("Hello "), SESSION_ID) == []
        events = transformer.translate(_text("world\nnext"), SESSION_ID)

        assert len(events) == 1
        assert events[0].type == SDKEventType.ASSISTANT
        assert events[0].content == "Hello world\n"
        assert events[0].session_id == SESSION_ID
        # The part after the last newline stays buffered until the end.
        tail = transformer.flush(SESSION_ID)
        assert [e.content for e in tail] == ["next"]

    def test_flush_with_nothing_buffered_emits_nothing(self, transformer):
        assert transformer.flush(SESSION_ID) == []

    def test_a_new_message_flushes_the_previous_one(self, transformer):
        transformer.translate(_text("first", message_id="msg_1"), SESSION_ID)
        events = transformer.translate(_text("second", message_id="msg_2"), SESSION_ID)

        assert [(e.type, e.content) for e in events] == [(SDKEventType.ASSISTANT, "first")]
        assert [e.content for e in transformer.flush(SESSION_ID)] == ["second"]

    def test_thought_chunks_become_thinking(self, transformer):
        events = _run(transformer, [_thought("Let me think"), _thought(" about it.\n")])

        assert [(e.type, e.content) for e in events] == [
            (SDKEventType.THINKING, "Let me think about it.\n"),
        ]

    def test_switching_from_thought_to_text_flushes_the_thought(self, transformer):
        events = _run(transformer, [_thought("plan"), _text("Answer")])

        assert [(e.type, e.content) for e in events] == [
            (SDKEventType.THINKING, "plan"),
            (SDKEventType.ASSISTANT, "Answer"),
        ]

    def test_empty_chunks_are_dropped(self, transformer):
        assert _run(transformer, [_text(""), {"sessionUpdate": "agent_message_chunk", "content": {"type": "image"}}]) == []


# ===========================================================================
# Tool lifecycle
# ===========================================================================

class TestToolLifecycle:
    def test_pending_then_in_progress_then_completed(self, transformer):
        updates = [
            _text("Reading the file"),
            _tool_call("call_1", "read"),
            _tool_update("call_1", "in_progress", raw_input={"filePath": "/app/workspace/a.txt"}),
            _tool_update("call_1", "completed", output="file body"),
        ]

        events = _run(transformer, updates)

        assert [e.type for e in events] == [
            SDKEventType.ASSISTANT,  # flushed before the tool block
            SDKEventType.TOOL_USE,
            SDKEventType.TOOL_RESULT,
        ]
        use, result = events[1], events[2]
        assert use.tool_name == "read"
        assert use.metadata["tool_call_id"] == "call_1"
        assert use.metadata["tool_input"]
        assert use.content.startswith("Using tool: read\nInput: ")
        assert result.content == "file body"
        assert result.metadata == {"tool_call_id": "call_1", "tool_name": "read"}

    def test_one_tool_use_per_call_even_with_repeated_in_progress(self, transformer):
        events = _run(transformer, [
            _tool_call("call_1", "grep"),
            _tool_update("call_1", "in_progress", raw_input={"pattern": "x"}),
            _tool_update("call_1", "in_progress", raw_input={"pattern": "x"}),
            _tool_update("call_1", "completed", output="match"),
            _tool_update("call_1", "completed", output="match"),
        ])

        assert [e.type for e in events] == [SDKEventType.TOOL_USE, SDKEventType.TOOL_RESULT]

    def test_pending_tool_call_alone_emits_nothing(self, transformer):
        assert _run(transformer, [_tool_call("call_1", "read")]) == []

    def test_terminal_update_without_in_progress_still_emits_use_first(self, transformer):
        events = _run(transformer, [
            _tool_call("call_1", "glob", raw_input={"pattern": "*.py"}),
            _tool_update("call_1", "completed", output="a.py"),
        ])

        assert [e.type for e in events] == [SDKEventType.TOOL_USE, SDKEventType.TOOL_RESULT]
        assert events[0].tool_name == "glob"

    def test_failed_tool_becomes_an_error_result(self, transformer):
        events = _run(transformer, [
            _tool_call("call_1", "shell"),
            _tool_update("call_1", "in_progress", raw_input={"command": "false"}),
            _tool_update("call_1", "failed", raw_output={"error": {"message": "exit code 1"}}),
        ])

        result = events[-1]
        assert result.type == SDKEventType.TOOL_RESULT
        assert result.content == "Error: exit code 1"
        assert result.metadata["is_error"] is True

    def test_failed_tool_without_detail_has_a_generic_error(self, transformer):
        events = _run(transformer, [_tool_call("c", "read"), _tool_update("c", "failed")])

        assert events[-1].content == "Error: Tool execution failed"

    def test_opencode_2_names_map_to_unified_names(self, transformer):
        events = _run(transformer, [
            _tool_call("c1", "shell"),
            _tool_update("c1", "in_progress", raw_input={"command": "ls"}),
            _tool_call("c2", "subagent"),
            _tool_update("c2", "in_progress", raw_input={"prompt": "go"}),
        ])

        assert [e.tool_name for e in events if e.type == SDKEventType.TOOL_USE] == ["bash", "task"]

    def test_injected_cwd_is_dropped_from_the_input(self, transformer):
        events = _run(transformer, [
            _tool_call("c", "shell"),
            _tool_update("c", "in_progress", raw_input={"command": "ls", "cwd": "/app/workspace"}),
        ])

        assert "cwd" not in json.dumps(events[0].metadata["tool_input"])

    # Unseen-call shapes below are the in_progress/failed updates OpenCode
    # 2.2.5 sends (Kind/MCP probe): ``title`` is the tool name, or the
    # command for shell; a completed update carries neither kind nor title.
    @pytest.mark.parametrize("kind,title,expected", [
        ("read", "read", "read"), ("edit", "edit", "edit"), ("edit", "write", "write"),
        ("execute", "echo hi", "bash"), ("fetch", "webfetch", "webfetch"),
        ("edit", "Child task: edit", "edit"),
    ])
    def test_unseen_call_named_from_kind_when_title_confirms_a_builtin(self, transformer, kind, title, expected):
        events = _run(transformer, [
            {"sessionUpdate": "tool_call_update", "toolCallId": "c", "status": "in_progress",
             "title": title, "kind": kind},
            {"sessionUpdate": "tool_call_update", "toolCallId": "c", "status": "completed",
             "content": [{"type": "content", "content": {"type": "text", "text": "ok"}}]},
        ])

        assert [e.type for e in events] == [SDKEventType.TOOL_USE, SDKEventType.TOOL_RESULT]
        assert events[0].tool_name == expected
        assert "tool_name_unknown" not in events[0].metadata
        assert events[1].metadata["tool_name"] == expected

    @pytest.mark.parametrize("kind,title", [
        # MCP server "apply" + tool "patch": OpenCode gives it kind edit.
        ("edit", "apply_patch"), ("edit", "Apply_Patch"),
        # A kind whose title is not that kind's built-in.
        ("edit", "/app/workspace/notes.md"), ("read", "probe_read"),
        ("fetch", "https://example.com"), ("edit", ""),
    ])
    def test_unseen_call_with_an_unconfirmed_kind_is_an_unknown_tool(self, transformer, kind, title):
        events = _run(transformer, [
            {"sessionUpdate": "tool_call_update", "toolCallId": "c", "status": "in_progress",
             "title": title, "kind": kind},
        ])

        assert events[0].tool_name == "tool"
        assert events[0].metadata["tool_name_unknown"] is True

    def test_seen_mcp_call_with_an_edit_kind_keeps_its_own_name(self, transformer):
        events = _run(transformer, [
            _tool_call("c", "apply_patch", title="apply_patch", kind="edit"),
            _tool_update("c", "in_progress", raw_input={}),
        ])

        assert events[0].tool_name == "apply_patch"
        assert "tool_name_unknown" not in events[0].metadata

    @pytest.mark.parametrize("kind", ["other", "think", "delete", "move", "switch_mode", "search", None])
    def test_unseen_call_of_another_kind_is_an_unknown_tool(self, transformer, kind):
        update = {"sessionUpdate": "tool_call_update", "toolCallId": "c", "status": "completed",
                  "title": "mcp_server_do_thing"}
        if kind is not None:
            update["kind"] = kind
        events = _run(transformer, [update])

        use = events[0]
        assert use.type == SDKEventType.TOOL_USE
        assert use.tool_name == "tool"
        assert use.metadata["tool_name_unknown"] is True
        assert "mcp_server_do_thing" not in use.tool_name

    def test_long_output_is_truncated(self, transformer):
        events = _run(transformer, [
            _tool_call("c", "read"),
            _tool_update("c", "completed", output="x" * 2000),
        ])

        assert len(events[-1].content) == 500

    def test_question_tool_is_left_to_the_elicitation(self, transformer):
        """OpenCode 2 asks through elicitation/create; the tool call itself is silent."""
        events = _run(transformer, [
            _tool_call("q", "question"),
            _tool_update("q", "in_progress", raw_input={"questions": []}),
            _tool_update("q", "completed", output="answered"),
        ])

        assert events == []

    def test_parallel_calls_keep_their_own_names(self, transformer):
        events = _run(transformer, [
            _tool_call("a", "read"),
            _tool_call("b", "grep"),
            _tool_update("b", "in_progress", raw_input={"pattern": "y"}),
            _tool_update("a", "in_progress", raw_input={"filePath": "f"}),
            _tool_update("a", "completed", output="A"),
            _tool_update("b", "completed", output="B"),
        ])

        pairs = [(e.type, e.metadata.get("tool_call_id"), e.metadata.get("tool_name") or e.tool_name) for e in events]
        assert pairs == [
            (SDKEventType.TOOL_USE, "b", "grep"),
            (SDKEventType.TOOL_USE, "a", "read"),
            (SDKEventType.TOOL_RESULT, "a", "read"),
            (SDKEventType.TOOL_RESULT, "b", "grep"),
        ]


# ===========================================================================
# Plan, usage, ignored updates
# ===========================================================================

class TestPlanAndOtherUpdates:
    def test_plan_rides_the_todowrite_path(self, transformer):
        events = _run(transformer, [
            _text("Planning"),
            {"sessionUpdate": "plan", "entries": [
                {"content": "Write tests", "status": "in_progress", "priority": "high"},
                {"content": "Ship", "status": "pending", "priority": "low"},
            ]},
        ])

        assert [e.type for e in events] == [SDKEventType.ASSISTANT, SDKEventType.TOOL_USE]
        plan = events[1]
        assert plan.tool_name == "todowrite"
        assert plan.metadata["tool_input"] == {"todos": [
            {"content": "Write tests", "status": "in_progress"},
            {"content": "Ship", "status": "pending"},
        ]}
        assert plan.metadata["acp_update"] == "plan"

    def test_empty_plan_emits_nothing(self, transformer):
        assert _run(transformer, [{"sessionUpdate": "plan", "entries": []}]) == []

    @pytest.mark.parametrize("kind", [
        "usage_update", "available_commands_update", "user_message_chunk",
        "current_mode_update", "config_option_update", "session_info_update",
        "something_new",
    ])
    def test_updates_without_an_event(self, transformer, kind):
        update = {"sessionUpdate": kind, "used": 10, "size": 1000, "cost": {"amount": 0.01, "currency": "USD"}}
        assert transformer.translate(update, SESSION_ID) == []

    def test_non_dict_update_is_ignored(self, transformer):
        assert transformer.translate("nope", SESSION_ID) == []  # type: ignore[arg-type]

    def test_reset_forgets_buffers_and_calls(self, transformer):
        transformer.translate(_text("dangling"), SESSION_ID)
        transformer.translate(_tool_call("c", "read"), SESSION_ID)
        transformer.translate(_tool_update("c", "in_progress", raw_input={"filePath": "f"}), SESSION_ID)

        transformer.reset()

        assert transformer.flush(SESSION_ID) == []
        # The call id is free again: a new prompt that reuses it gets its own TOOL_USE.
        events = transformer.translate(_tool_update("c", "in_progress", raw_input={"filePath": "f"}), SESSION_ID)
        assert [e.type for e in events] == [SDKEventType.TOOL_USE]


class TestEventLogging:
    def test_dump_flag_writes_every_update(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DUMP_LLM_SESSION", "true")
        transformer = OpenCodeEventTransformer(str(tmp_path))

        transformer.translate(_text("hello\n"), SESSION_ID)

        logs = list((tmp_path / "logs").glob("opencode_session*.jsonl"))
        assert logs, "DUMP_LLM_SESSION=true must write a JSONL session dump"
        assert "agent_message_chunk" in logs[0].read_text()
