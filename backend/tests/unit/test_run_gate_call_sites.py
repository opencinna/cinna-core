"""Every way into an agent's container, and every place that claims a user.

The run gate (``app/services/agents/run_gate.py``) is only as good as its list
of entry points. A new call into the container, or a new place that stamps a
message with ``acting_user_id``, fails here until somebody decides whose run it
is and lists it. See ``docs/plans/plugin-requirements-cloud.md`` section 1.4.
"""
import ast
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

import app as app_package

APP = Path(app_package.__file__).parent

# How a listed site is leased:
CHAT = "chat: SessionStreamProcessor._run_lease decides"
LEASED_HERE = "its own function takes the lease"
LEASED_BY_CALLER = "every caller takes the lease (LEASED_CALLERS)"
NEITHER = "a fixed command of the owner's own UI: no lease, no mark"

CONTAINER_CALLS = {
    "stream_chat", "stream_command", "exec_command",
    "open_sync_websocket", "open_shell_websocket",
    "call_webapp_api", "proxy_agent_api",
}

CONTAINER_SITES = {
    ("api/routes/agent_api.py", "proxy_agent_api", "proxy_agent_api"): LEASED_HERE,
    ("api/routes/agent_api_public.py", "consumer_proxy", "proxy_agent_api"): LEASED_HERE,
    ("api/routes/webapp.py", "webapp_data_api", "call_webapp_api"): LEASED_HERE,
    ("api/routes/webapp_public.py", "webapp_public_data_api", "call_webapp_api"): LEASED_HERE,
    ("services/agents/agent_schedule_scheduler.py", "_execute_script_trigger", "exec_command"): LEASED_HERE,
    ("services/agents/agent_status_service.py", "AgentStatusService._run_refresh_command", "exec_command"): NEITHER,
    ("services/agents/agent_webhook_service.py", "AgentWebhookService._fire_script", "exec_command"): LEASED_HERE,
    ("services/cli/account_cli_service.py", "AccountCLIService.call_agent_api", "proxy_agent_api"): LEASED_HERE,
    ("services/cli/cli_service.py", "CLIService.stream_exec", "stream_command"): LEASED_BY_CALLER,
    ("services/cli/cli_service.py", "CLIService._relay_sync", "open_sync_websocket"): LEASED_BY_CALLER,
    ("services/environments/environment_console_service.py", "EnvironmentConsoleService.run_terminal_tunnel", "open_shell_websocket"): LEASED_BY_CALLER,
    ("services/improvement/session_snapshot_service.py", "SessionSnapshotService.capture_memory", "exec_command"): NEITHER,
    ("services/sessions/message_service.py", "MessageService.send_message_to_environment_stream", "stream_chat"): CHAT,
    ("services/sessions/message_service.py", "MessageService.stream_command_via_agent_env", "stream_command"): CHAT,
}

# The only callers of the functions whose lease is taken elsewhere.
LEASED_CALLERS = {
    "stream_exec": {("api/routes/cli.py", "exec_command")},
    "_relay_sync": {("services/cli/cli_service.py", "CLIService.run_sync_tunnel")},
    "run_sync_tunnel": {("api/routes/cli.py", "sync_stream_ws")},
    "run_terminal_tunnel": {("api/routes/environments.py", "environment_terminal_ws")},
    "send_message_to_environment_stream": {
        ("services/sessions/message_service.py", "MessageService.stream_message_with_events"),
    },
    "stream_message_with_events": {
        ("services/sessions/stream_processor.py", "SessionStreamProcessor._stream_batches"),
    },
    "stream_command_via_agent_env": {
        ("services/sessions/stream_processor.py", "SessionStreamProcessor._stream_batches"),
    },
    "_stream_batches": {
        ("services/sessions/stream_processor.py", "SessionStreamProcessor._process_inner"),
    },
}

# Where a stamp comes from: (function, called function, the value's source).
# Passing one's own ``acting_user_id`` parameter on is not listed.
STAMPS = {
    ("api/routes/agents.py", "respond_to_task", "send_session_message", "current_user.id"),
    ("api/routes/input_tasks.py", "reply_delegation", "reply", "current_user.id"),
    ("api/routes/input_tasks.py", "create_task", "_auto_execute_task", "current_user.id"),
    ("api/routes/input_tasks.py", "execute_task", "execute_task", "current_user.id"),
    ("api/routes/messages.py", "send_message_stream", "send_session_message",
     "None if isinstance(caller, GuestShareContext) else caller.id"),
    ("api/routes/sessions.py", "recover_session", "mark_session_for_recovery", "current_user.id"),
    ("services/a2a/a2a_request_handler.py", "*", "ingest_inbound_message", "self._acting_user_id()"),
    ("services/a2a/a2a_request_handler.py", "*", "send_session_message", "self._acting_user_id()"),
    ("services/addons/capability_proposal_service.py", "*", "execute_task",
     "run_gate.agent_stamp(db, proposal.session_id, target)"),
    ("services/addons/capability_proposal_service.py", "*", "create_message",
     "CapabilityProposalService._continuation_stamp(db, chat)"),
    ("services/agents/agent_schedule_scheduler.py", "_execute_static_prompt",
     "ingest_inbound_message", "agent.owner_id"),
    ("services/agents/agent_schedule_scheduler.py", "_execute_script_trigger",
     "ingest_inbound_message", "agent.owner_id"),
    ("services/agents/agent_service.py", "AgentService.create_agent_task", "execute_task",
     "run_gate.agent_stamp(session, source_session_id, target_agent)"),
    ("services/external/external_a2a_request_handler.py",
     "ExternalA2ARequestHandler._resolve_agent_context", "TargetContext", "user.id"),
    ("services/tasks/input_task_service.py", "InputTaskService.create_task_from_agent",
     "execute_task", "run_gate.agent_stamp(db_session, source_session_id, "
     "db_session.get(Agent, task.selected_agent_id), sender_agent_id=sender_agent_id)"),
    ("services/tasks/input_task_service.py", "InputTaskService.deliver_feedback_to_source",
     "create_message", "feedback_stamp"),
    ("services/tasks/input_task_service.py", "InputTaskService.create_subtask",
     "_auto_execute_task", "run_gate.agent_stamp(db_session, data.source_session_id, "
     "db_session.get(Agent, assigned_agent_id), sender_agent_id=sender_agent_id)"),
    ("services/tasks/task_protocol_service.py", "TaskProtocolService.reply", "reply",
     "TaskProtocolService._reply_stamp(db, session, result.get('session_id'))"),
    ("services/tasks/task_protocol_service.py", "TaskProtocolService.reply",
     "send_session_message", "TaskProtocolService._reply_stamp(db, session, linked.id)"),
    ("services/tasks/task_trigger_service.py", "TaskTriggerService.poll_due_triggers",
     "fire_trigger", "trigger.owner_id"),
}

# ``acting_user_id`` of something else: who edits a knowledge source.
UNRELATED_STAMP_MODULES = {
    "api/routes/knowledge_sources.py",
    "services/knowledge/knowledge_source_service.py",
}

Site = tuple[str, str, ast.AST]


def _walk(module: str, node: ast.AST, scope: tuple[str, ...] = ()) -> Iterator[Site]:
    yield module, ".".join(scope), node
    if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
        scope = (*scope, node.name)
    for child in ast.iter_child_nodes(node):
        yield from _walk(module, child, scope)


def _sites() -> Iterator[Site]:
    """Every node of the backend with its module and its enclosing function."""
    for path in sorted(APP.rglob("*.py")):
        module = path.relative_to(APP).as_posix()
        if not module.startswith(("env-templates/", "alembic/")):
            yield from _walk(module, ast.parse(path.read_text()))


def _inspected(node: ast.AST) -> bool:
    """The node kinds the tests look at; a kept node keeps its subtree, so no more."""
    return isinstance(node, ast.Attribute | ast.Constant | ast.Call | ast.Assign)


# A fixture, not a module global: a global would hold every AST of the backend in
# each xdist worker, which collects this file, for the whole run.
@pytest.fixture(scope="module")
def sites() -> Iterator[list[Site]]:
    kept = [site for site in _sites() if _inspected(site[2])]
    yield kept
    kept.clear()


def _references(sites: list[Site], names: set[str]) -> Iterator[tuple[str, str, str]]:
    """Every use of ``x.<name>``, called or handed on as a value."""
    for module, function, node in sites:
        if isinstance(node, ast.Attribute) and node.attr in names:
            yield module, function, node.attr


def _takes_a_lease(sites: list[Site], module: str, function: str) -> bool:
    """Whether ``run_gate`` is used in the function the site is in."""
    return any(
        m == module and f == function and isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name) and node.value.id == "run_gate"
        for m, f, node in sites
    )


def test_every_call_into_the_container_is_listed_as_somebodys_run(sites: list[Site]) -> None:
    found = Counter(_references(sites, CONTAINER_CALLS))
    assert set(found) - set(CONTAINER_SITES) == set(), (
        "new call into an agent container: decide whose run it is (run_gate) and list it"
    )
    assert set(CONTAINER_SITES) - set(found) == set(), "listed call site is gone"
    assert {site: n for site, n in found.items() if n != 1} == {}, (
        "a second call in a listed function"
    )


def test_no_container_call_is_reached_by_name(sites: list[Site]) -> None:
    """``getattr(connector, "stream_chat")`` would pass the test above by."""
    by_name = {
        (module, node.value)
        for module, _function, node in sites
        if isinstance(node, ast.Constant) and node.value in CONTAINER_CALLS
    }
    assert by_name <= set(), by_name


def test_sites_that_take_their_own_lease_take_it(sites: list[Site]) -> None:
    for (module, function, _method), how in CONTAINER_SITES.items():
        if how is LEASED_HERE:
            assert _takes_a_lease(sites, module, function), (module, function)
        elif how is NEITHER:
            assert not _takes_a_lease(sites, module, function), (module, function)


def test_functions_leased_by_their_caller_have_only_leasing_callers(sites: list[Site]) -> None:
    found: dict[str, set[tuple[str, str]]] = {name: set() for name in LEASED_CALLERS}
    for module, function, name in _references(sites, set(LEASED_CALLERS)):
        found[name].add((module, function))
    assert found == LEASED_CALLERS
    for name in ("stream_exec", "run_sync_tunnel", "run_terminal_tunnel"):
        for module, function in LEASED_CALLERS[name]:
            assert _takes_a_lease(sites, module, function), (module, function)
    processor = "services/sessions/stream_processor.py"
    assert _takes_a_lease(sites, processor, "SessionStreamProcessor._run_lease")


def test_every_place_that_claims_a_user_is_listed(sites: list[Site]) -> None:
    found = set()
    for module, function, node in sites:
        if not isinstance(node, ast.Call) or module in UNRELATED_STAMP_MODULES:
            continue
        for keyword in node.keywords:
            if keyword.arg != "acting_user_id":
                continue
            value = ast.unparse(keyword.value)
            if value == "acting_user_id":
                continue  # handing on one's own parameter
            called = ast.unparse(node.func).rsplit(".", 1)[-1]
            exact = (module, function, called, value)
            found.add(exact if exact in STAMPS else (module, "*", called, value))
    assert found - STAMPS == set(), (
        "new place that says a message is a user's: it must have authenticated them"
    )
    assert STAMPS - found == set(), "listed stamp is gone"


def test_a_stamp_is_written_nowhere_else(sites: list[Site]) -> None:
    """Only ``restamp_for_resend`` assigns the column, and it only clears it."""
    assignments = {
        (module, function, ast.unparse(node.value))
        for module, function, node in sites
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Attribute) and target.attr == "acting_user_id"
    }
    assert assignments == {
        ("services/agents/run_gate.py", "restamp_for_resend", "None"),
    }
