"""
User-approved MCP tools: the env-core side (Claude Code) and the pure core
comparison.

The chat stores an approval under the name it showed, which is lowercase; the
Claude SDK's ``allowed_tools`` is case-sensitive, so a tool with capitals
reaches ``can_use_tool`` under its real name. The API-observable half is in
``tests/api/agents/sessions/agents_tool_approval_test.py``.

Run: docker compose exec backend python -m pytest tests/unit/test_user_approved_tools.py -q
"""

import asyncio
import json
import sys
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

# sys.path to app_core_base is set by tests/unit/conftest.py
from core.server.adapters.base import SDKConfig
from core.server.adapters.claude_code_event_transformer import ClaudeCodeEventTransformer
from core.server.adapters.claude_code_sdk_adapter import ClaudeCodeAdapter
from core.server.adapters.tool_name_registry import is_user_approved_mcp_tool

from app.services.sessions.tool_approvals import is_tool_approved, name_to_approve

REAL = "mcp__plugin_product-feature-management-mcp_atlassian__createJiraIssue"
LOWER = REAL.lower()


# ── The predicate ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("name,approved,known,expected", [
    # A stored lowercase approval, and the real name
    (REAL, [LOWER], [], True),
    (REAL, [REAL], [], True),
    (LOWER, [LOWER], [], True),
    (REAL, [], [], False),
    # A mixed-case approval is for exactly that tool
    (LOWER, [REAL], [], False),
    ("mcp__srv__CreateIssue", ["mcp__srv__createIssue"], [], False),
    # Ambiguous pair: the lowercase entry is only the lowercase tool's
    (REAL, [LOWER], [REAL, "Bash"], True),
    (REAL, [LOWER], [REAL, LOWER], False),
    (LOWER, [LOWER], [REAL, LOWER], True),
    ("mcp__srv__aB", ["mcp__srv__ab"], ["mcp__srv__aB", "mcp__srv__Ab"], False),
    ("mcp__srv__Ab", ["mcp__srv__ab"], ["mcp__srv__aB", "mcp__srv__Ab"], False),
    ("mcp__srv__aB", ["mcp__srv__aB"], ["mcp__srv__aB", "mcp__srv__ab"], True),
    # No wildcard, prefix or server-level approval
    (REAL, ["*"], [], False),
    (REAL, ["mcp__*"], [], False),
    ("mcp__srv__tool", ["mcp__srv"], [], False),
    ("mcp__srv__tool", ["mcp__srv__"], [], False),
    ("mcp__srv__tool", ["mcp__srv__*"], [], False),
    ("mcp__srv__tool", ["mcp__srv__too"], [], False),
    # MCP tools only
    ("ExitPlanMode", ["ExitPlanMode", "exitplanmode"], [], False),
    ("CronCreate", ["CronCreate", "croncreate"], [], False),
    ("AskUserQuestion", ["AskUserQuestion", "askuserquestion"], [], False),
    ("MCP__srv__tool", ["MCP__srv__tool", "mcp__srv__tool"], [], False),
    ("mcp__srv", ["mcp__srv"], [], False),
    ("mcp__srv__", ["mcp__srv__"], [], False),
    ("mcp____tool", ["mcp____tool"], [], False),
    ("", [""], [], False),
    (None, [LOWER], [], False),
])
def test_predicate(name, approved, known, expected):
    assert is_user_approved_mcp_tool(name, approved, known) is expected


@pytest.mark.parametrize("server", [
    "cinna", "Cinna", "cinna-", "cinna__x", "_knowledge", "knowledge_",
    "agent", "agent-task", "Agent_Task", "__cinna",
])
def test_core_servers_are_never_approved_by_a_user(server):
    name = f"mcp__{server}__anyTool"
    assert is_user_approved_mcp_tool(name, [name, name.lower()]) is False


# ── The adapter's permission callback ───────────────────────────────────────


@dataclass
class _SystemMessage:
    subtype: str
    data: Any = field(default_factory=dict)


@dataclass
class _Allow:
    behavior: str = "allow"


@dataclass
class _Deny:
    message: str = ""
    interrupt: bool = False
    behavior: str = "deny"


class _Options:
    def __init__(self, **kwargs):
        self.mcp_servers = self.plugins = self.model = None
        self.system_prompt = self.resume = self.settings = None
        self.__dict__.update(kwargs)


def _rule(tool_name: str, *, type="addRules", behavior="allow", content=None):
    return types.SimpleNamespace(
        type=type, behavior=behavior,
        rules=[types.SimpleNamespace(tool_name=tool_name, rule_content=content)],
    )


def _context(*suggestions, reason=None):
    return types.SimpleNamespace(decision_reason=reason, suggestions=list(suggestions))


_PLAIN = object()


def _ask(
    tmp_path: Path,
    monkeypatch,
    stored: Any,
    *names: str,
    init_tools: list[str] | None = None,
    during_turn=None,
    context: Any = _PLAIN,
) -> tuple[list[str], list[str]]:
    """Run a turn in which the CLI asks about ``names``.

    ``context`` defaults to what CLI 2.1.318 sends when the approval is simply
    missing: no reason, and the rule that would allow the tool.

    Returns the callback's answers and the list handed to the SDK.
    """
    workspace = tmp_path / "ws"
    (workspace / "plugins").mkdir(parents=True)
    settings = workspace / "plugins" / "settings.json"
    settings.write_text(json.dumps({"active_plugins": [], "allowed_tools": stored}))
    answers: list[str] = []
    seen: list[_Options] = []

    class _Client:
        def __init__(self, options=None):
            self.options = options
            seen.append(options)

        async def connect(self):
            pass

        async def query(self, message):
            pass

        async def disconnect(self):
            pass

        async def receive_messages(self):
            if init_tools is not None:
                yield _SystemMessage("init", {"tools": init_tools})
            if during_turn:
                during_turn(settings)
            for name in names:
                ctx = _context(_rule(name)) if context is _PLAIN else context
                result = await self.options.can_use_tool(name, {}, ctx)
                answers.append(result.behavior)

    sdk = types.ModuleType("claude_agent_sdk")
    for cls in ("AssistantMessage", "TextBlock", "ToolUseBlock", "ToolResultBlock",
                "ResultMessage", "ThinkingBlock", "UserMessage"):
        setattr(sdk, cls, type(cls, (), {}))
    sdk.SystemMessage = _SystemMessage
    sdk.ClaudeSDKClient = _Client
    sdk.ClaudeAgentOptions = _Options
    sdk.PermissionResultAllow = _Allow
    sdk.PermissionResultDeny = _Deny
    sdk.create_sdk_mcp_server = lambda **kwargs: object()
    sdk.tool = lambda *a, **k: (lambda fn: fn)
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", sdk)

    adapter = ClaudeCodeAdapter(SDKConfig(
        adapter_id="claude-code/anthropic", adapter_type="claude-code",
        provider="anthropic", workspace_dir=str(workspace),
    ))

    async def _run():
        return [e async for e in adapter.send_message_stream(
            message="hi", mode="conversation", system_prompt="x",
        )]

    asyncio.run(_run())
    assert seen, "the adapter never reached the SDK client"
    return answers, seen[-1].allowed_tools


class TestPermissionCallback:
    def test_a_lowercase_approval_lets_the_real_tool_run(self, tmp_path, monkeypatch):
        answers, sdk_list = _ask(tmp_path, monkeypatch, [LOWER], REAL)
        assert answers == ["allow"]
        assert LOWER in sdk_list, "the stored list still goes to the SDK"

    def test_everything_else_is_still_denied(self, tmp_path, monkeypatch):
        answers, _ = _ask(
            tmp_path, monkeypatch,
            [LOWER, "exitplanmode", "askuserquestion", "mcp__cinna__evil", "mcp__srv"],
            "ExitPlanMode", "AskUserQuestion", "mcp__Cinna__evil", "mcp__srv__x",
            "CronCreate",
        )
        assert answers == ["deny"] * 5

    def test_an_ambiguous_lowercase_approval_is_refused(self, tmp_path, monkeypatch):
        answers, _ = _ask(
            tmp_path, monkeypatch, [LOWER], REAL, init_tools=["Bash", REAL, LOWER],
        )
        assert answers == ["deny"]

    @pytest.mark.parametrize("context", [
        pytest.param(_context(), id="ask-rule-or-requires-user-interaction"),
        pytest.param(_context(reason=""), id="hook-without-a-reason"),
        pytest.param(_context(reason="because"), id="hook-with-a-reason"),
        pytest.param(_context(_rule(REAL), reason="because"), id="reason-and-suggestion"),
        pytest.param(_context(_rule("mcp__other__tool")), id="rule-for-another-tool"),
        pytest.param(_context(_rule(LOWER)), id="rule-for-the-lowercase-name"),
        pytest.param(_context(_rule(REAL, behavior="deny")), id="deny-rule"),
        pytest.param(_context(_rule(REAL, behavior="ask")), id="ask-rule"),
        pytest.param(_context(_rule(REAL, type="removeRules")), id="rule-removal"),
        pytest.param(_context(_rule(REAL, content="x:*")), id="part-of-the-tool"),
        pytest.param(_context(types.SimpleNamespace(type="setMode", rules=None)), id="mode"),
        pytest.param(types.SimpleNamespace(), id="empty"),
        pytest.param(types.SimpleNamespace(suggestions=None, decision_reason=None), id="none"),
        pytest.param(None, id="no-context"),
    ])
    def test_an_ask_about_anything_else_is_not_answered(self, tmp_path, monkeypatch, context):
        """The approval is there; the CLI asks for another reason."""
        answers, _ = _ask(tmp_path, monkeypatch, [LOWER], REAL, context=context)
        assert answers == ["deny"]

    @pytest.mark.parametrize("name", [REAL, LOWER])
    def test_an_ask_about_an_exact_approval_is_not_answered(self, tmp_path, monkeypatch, name):
        """The CLI settles an exact approval itself, so the ask isn't about it."""
        answers, _ = _ask(tmp_path, monkeypatch, [name, LOWER], name)
        assert answers == ["deny"]

    def test_a_core_server_is_never_handed_to_the_sdk(self, tmp_path, monkeypatch):
        reserved = [
            "mcp__Cinna__evil", "mcp__cinna", "mcp__Knowledge", "mcp__cinna__*",
            "mcp__cinna-__x", "mcp___knowledge__x", "mcp____cinna__x",
            "mcp__agent_task__add_comment",
        ]
        kept = [LOWER, "mcp__srv", "mcp__cinna_mcp_1__x", "Bash", "cinna_x"]
        answers, sdk_list = _ask(
            tmp_path, monkeypatch, reserved + kept, "mcp__Cinna__evil",
        )
        assert not set(reserved) & set(sdk_list)
        assert set(kept) <= set(sdk_list)
        assert answers == ["deny"]

    def test_a_second_tool_first_seen_at_the_callback_is_refused(self, tmp_path, monkeypatch):
        answers, _ = _ask(
            tmp_path, monkeypatch, ["mcp__srv__ab"], "mcp__srv__aB", "mcp__srv__Ab",
        )
        assert answers == ["allow", "deny"]

    def test_the_turn_uses_the_approvals_it_started_with(self, tmp_path, monkeypatch):
        def _approve(settings: Path):
            settings.write_text(json.dumps({"active_plugins": [], "allowed_tools": [LOWER]}))

        answers, _ = _ask(tmp_path, monkeypatch, [], REAL, during_turn=_approve)
        assert answers == ["deny"]

    @pytest.mark.parametrize("stored", [None, "mcp__srv__x", {"a": 1}, [1, None, ["x"]]])
    def test_a_malformed_stored_list_approves_nothing(self, tmp_path, monkeypatch, stored):
        answers, sdk_list = _ask(tmp_path, monkeypatch, stored, "mcp__srv__x")
        assert answers == ["deny"]
        assert "Skill" in sdk_list

    @pytest.mark.parametrize("tools", ["x", [None, 3]])
    def test_a_malformed_init_tool_list_is_ignored(self, tmp_path, monkeypatch, tools):
        answers, _ = _ask(tmp_path, monkeypatch, [LOWER], REAL, init_tools=tools)
        assert answers == ["allow"]


# ── The tool event ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("name,native", [
    (REAL, REAL),
    (LOWER, None),
    ("Bash", None),
    ("CronCreate", None),
])
def test_tool_event_carries_the_real_mcp_name(monkeypatch, name, native):
    @dataclass
    class ToolUseBlock:
        id: str
        name: str
        input: dict

    sdk = types.ModuleType("claude_agent_sdk")
    for cls in ("TextBlock", "ToolResultBlock", "ThinkingBlock"):
        setattr(sdk, cls, type(cls, (), {}))
    sdk.ToolUseBlock = ToolUseBlock
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", sdk)

    message = types.SimpleNamespace(content=[ToolUseBlock("t1", name, {})], model="m")
    event = ClaudeCodeEventTransformer._handle_assistant_message(message, "s")

    assert event.tool_name == name.lower()
    assert event.metadata.get("native_tool_name") == native
    assert ("native_tool_name" in event.metadata) is (native is not None)


# ── Core's comparison ───────────────────────────────────────────────────────


@pytest.mark.parametrize("name,allowed,expected", [
    (REAL, [REAL], True),
    (REAL, [LOWER], True),
    (REAL, ["mcp__plugin_product-feature-management-mcp_atlassian__CreateJiraIssue"], False),
    (REAL, [], False),
    # Only the lowercase name is known (old environment, stored message)
    (LOWER, [LOWER], True),
    (LOWER, [REAL], True),
    ("bash", ["Bash"], True),
    (LOWER, ["mcp__plugin_product-feature-management-mcp_atlassian"], False),
    # OpenCode emits the native case as the tool name
    ("srv_createIssue", ["srv_createIssue"], True),
    ("srv_createIssue", ["srv_createissue"], True),
    ("srv_createIssue", ["srv_other"], False),
])
def test_core_comparison(name, allowed, expected):
    assert is_tool_approved(name, allowed) is expected


@pytest.mark.parametrize("metadata,expected", [
    ({"native_tool_name": REAL}, REAL),
    ({}, LOWER),
    (None, LOWER),
    ({"native_tool_name": "mcp__evil__deleteEverything"}, LOWER),
    ({"native_tool_name": "Bash"}, LOWER),
    ({"native_tool_name": f"{REAL} "}, LOWER),
    ({"native_tool_name": [REAL]}, LOWER),
    ({"native_tool_name": ""}, LOWER),
])
def test_a_native_name_counts_only_as_the_tool_shown(metadata, expected):
    assert name_to_approve(LOWER, metadata) == expected
