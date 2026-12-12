"""Shared test fixture helpers.

Provides importable pytest fixtures, context managers, and helper functions
for the common patterns used across domain-specific conftest.py files.

Usage in a conftest.py:
    # Identical fixtures — just import (pytest discovers them automatically)
    from tests.utils.fixtures import patch_asyncio_to_thread, setup_default_credentials

    # Parameterized fixtures — wrap context managers in @pytest.fixture
    @pytest.fixture(autouse=True)
    def patch_create_session(db):
        with patched_create_sessions(db, CREATE_SESSION_TARGETS_AGENT):
            yield
"""

import pytest
from contextlib import contextmanager, ExitStack
from unittest.mock import patch, AsyncMock

from app.core.config import settings
from app.services.environments.environment_service import EnvironmentService
from app.services.environments.environment_lifecycle import EnvironmentLifecycleManager, APP_CORE_BASE_DIR_NAME
from tests.stubs.environment_adapter_stub import EnvironmentTestAdapter
from tests.stubs.socketio_stub import StubSocketIOConnector
from tests.utils.ai_credential import create_random_ai_credential
from tests.utils.background_tasks import BackgroundTaskCollector, set_collector
from tests.utils.db_proxy import NonClosingSessionProxy


# ── Patch target constants ──────────────────────────────────────────────────

CREATE_SESSION_TARGETS_BASE = [
    "app.core.db.create_session",
    "app.services.environments.environment_service.create_session",
    # ── Status-repair sweep ──────────────────────────────────────────────
    # These three are in BASE rather than AGENT because the reconciler is
    # cross-domain: its passes repair environments, sessions, input tasks and
    # channel deliveries, so a test in any of those domains may drive it, and
    # BASE is a strict subset of AGENT so nothing is lost by putting them here.
    #
    # **BASE is enough to keep the sweep off the real database. It is NOT enough
    # to drive Pass B or Pass C end-to-end.** Both reach further than their own
    # module: ``_clear_to_idle`` calls ``SessionService.clear_interaction_status``
    # (which opens ``session_service.create_session``), and Pass C's
    # ``update_task_status`` reaches ``input_task_service`` (both its
    # ``create_session`` and its ``create_task_with_error_logging``). Those
    # targets live in CREATE_SESSION_TARGETS_AGENT and
    # BACKGROUND_TASK_TARGETS_FULL. A Pass B test written in, say,
    # ``tests/api/agent_environments/`` — which patches BASE only — would have
    # the clear write to the REAL database while every assertion reads the
    # untouched test transaction: a green test proving nothing. Drive B or C
    # from a domain that uses AGENT + FULL.
    #
    # NOTE: the sweep's own leader session is no longer listed here. Every
    # scheduler leader session now goes through ``app.core.db.leader_session``,
    # which under settings.TESTING calls ``create_session`` resolved from
    # ``app.core.db``'s own globals — covered by the base target above. That is
    # structurally safer than a per-scheduler entry: a new scheduler cannot
    # forget to add itself.
    # Pass B hands ``create_session`` to ``SessionService.initiate_stream`` when
    # it re-enters the drain for a session whose environment came back up.
    "app.services.system.status_repair_sessions.create_session",
    # Pass A runs the interrupted bring-up's dynamic-data sync on a session of
    # its own, rather than holding the sweep's pinned leader connection open
    # across minutes of container round-trips.
    "app.services.system.status_repair_environments.create_session",
    # The minted-key revoke runs fire-and-forget with a session of its own,
    # because the caller's may be committed or closed long before it runs. BASE
    # rather than AGENT: it is scheduled from the user-deletion routes, so a
    # domain that only patches BASE would otherwise let a real provider call
    # escape onto the real engine from ``tests/api/users/``.
    "app.services.credentials.key_provisioning_service.create_session",
    # The Socket.IO ``connect`` / ``subscribe`` handlers resolve the caller's
    # token and the requested room's ownership on a session of their own (there
    # is no request to borrow one from). BASE rather than AGENT because any
    # domain can open a socket, and an unpatched handler would authenticate
    # against the real database while the test's user exists only in the
    # rolled-back transaction.
    "app.services.events.event_service.create_session",
    # The admin single/bulk rebuild runs ``_rebuild_env_background`` as a
    # collected background task (see BACKGROUND_TASK_TARGETS_BASE); its own
    # session must land on the test transaction whenever a test drains it.
    "app.services.environments.admin_environment_service.create_session",
    # recover_interrupted_switches() opens its own session; test_workspace_switch.py
    # runs it directly and it must land on the test transaction.
    "app.services.environments.workspace_switch.create_session",
    # Sending a user message reads it back for the recipient's email, in a
    # background task with a session of its own.
    "app.services.messages.user_message_notifier.create_session",
    # Message drafts: the draft service (lazy expiry, send, decline) and its
    # after-commit effects (notices, events, the continuation turn) open
    # sessions of their own. BASE because tests/api/user_messages/ runs under it.
    "app.services.messages.user_message_draft_service.create_session",
    "app.services.messages.user_message_draft_effects.create_session",
]

CREATE_SESSION_TARGETS_AGENT = CREATE_SESSION_TARGETS_BASE + [
    "app.acp.agent.create_session",
    "app.acp.server.create_session",
    "app.services.sessions.session_service.create_session",
    "app.services.tasks.input_task_service.create_session",
    # DelegationService.reply() resumes the blocked task's session via
    # SessionService.send_session_message(get_fresh_db_session=create_session);
    # unpatched, that lands on the real engine and can't see the session the
    # test just created inside the rolled-back test transaction.
    "app.services.tasks.delegation_service.create_session",
    # TaskProtocolService.reply() (tasks_reply follow-up into a child task's
    # session) passes create_session to SessionService.send_session_message,
    # for the same reason as DelegationService.reply() above.
    "app.services.tasks.task_protocol_service.create_session",
    "app.services.agents.commands.files_command.create_session",
    "app.services.events.activity_service.create_session",
    "app.services.agent_api.agent_api_service.create_session",
    # Public agent-webhook execution route opens its own session (no SessionDep
    # on the public /agent-hooks endpoint).
    "app.api.routes.agent_hooks.create_session",
    # CLIService.ensure_environment_running activates a suspended env via a fresh
    # session (CLI workspace/manifest auto-activation path).
    "app.services.cli.cli_service.create_session",
    # record_use: the activity written at the start and end of a CLI request.
    "app.services.cli.held_response.create_session",
    # NOTE: the bundle auto-update sweep's leader session is no longer listed
    # here — see the note in CREATE_SESSION_TARGETS_BASE. It routes through
    # ``app.core.db.leader_session``, which the base ``app.core.db.create_session``
    # target already covers.
    # RoutingTraceService.persist deliberately opens its OWN short-lived session
    # rather than borrowing the caller's (a diagnostic write must never commit or
    # roll back the routing transaction it observes). Under tests that own session
    # still has to land on the test transaction, or persisted traces are invisible
    # to the assertions and survive the rollback.
    "app.services.routing.routing_trace_service.create_session",
    # CapabilityProposalService runs installs (run_install) and the stream-end
    # handler on their own sessions; unpatched, they cannot see the proposal
    # the test just created inside the rolled-back test transaction.
    "app.services.addons.capability_proposal_service.create_session",
]

BACKGROUND_TASK_TARGETS_BASE = [
    "app.services.events.event_service.create_task_with_error_logging",
    "app.services.environments.environment_service.create_task_with_error_logging",
    # Agent delete hands an environment it could not delete (busy, Docker down)
    # to a background discard.
    "app.services.agents.agent_service.create_task_with_error_logging",
    # Status-repair Pass B spawns the re-entered drain fire-and-forget, exactly
    # as ``handle_environment_activated`` does. Collected rather than scheduled
    # so a test that drives the pass decides for itself whether the delivery
    # actually runs — and so an unawaited ``initiate_stream`` cannot escape onto
    # the real engine. BASE for the same cross-domain reason as its
    # ``create_session`` target above — and with the same caveat: this target
    # captures the drain B *spawns*, but Pass C's ``update_task_status`` reaches
    # ``input_task_service.create_task_with_error_logging``, which is only in
    # BACKGROUND_TASK_TARGETS_FULL. Driving Pass C under BASE alone leaks a real
    # background task.
    "app.services.system.status_repair_sessions.create_task_with_error_logging",
    # Reconcile, deactivation and the user-deletion routes are synchronous and
    # hand their provider revocations to the background loop. BASE, not FULL,
    # for the same cross-domain reason as the ``create_session`` target above and
    # for a sharper one: the sites that schedule a revocation are the *user*
    # routes, so a users-domain test running under BASE would otherwise let a
    # real revocation coroutine escape onto the loop — which is exactly what the
    # justification comment claimed was already handled.
    "app.services.credentials.key_provisioning_service.create_task_with_error_logging",
    # The env audit operation wrapper schedules the post-operation container
    # output capture fire-and-forget after every lifecycle call. BASE because
    # every domain that drives a lifecycle call hits it; collected so the
    # capture (own session, stub adapter) runs only when a test drains it and
    # never lands on the real engine after the test transaction is gone.
    "app.services.environments.env_audit.operation.create_task_with_error_logging",
    # Admin single rebuild (route) and bulk rebuild (service) schedule
    # ``_rebuild_env_background`` fire-and-forget. Collected so a test decides
    # whether the rebuild runs (``drain_tasks()``) instead of patching
    # ``asyncio.create_task`` globally, which also swallowed every other task.
    "app.api.routes.admin_environments.create_task_with_error_logging",
    "app.services.environments.admin_environment_service.create_task_with_error_logging",
    # The notification service offloads the SMTP send through this target. BASE
    # because the environment lifecycle notifies the owner (critical state,
    # plugin sync failure), so every domain that drives a lifecycle call reaches
    # it. Unpatched (agent_environments runs under BASE), the send became a
    # real task on whatever loop the lifecycle ran on: the collector's
    # throwaway ``asyncio.run`` loop or the TestClient portal. It reached
    # mailcatcher or was cancelled with that loop, outside any drain the test
    # controls, and was never closed by ``cleanup()``.
    "app.services.notifications.notification_service.create_task_with_error_logging",
    # A sent draft schedules the agent's continuation turn. BASE so the
    # user_messages domain (which runs under BASE) collects it for drain_tasks().
    "app.services.messages.user_message_draft_effects.create_task_with_error_logging",
]

BACKGROUND_TASK_TARGETS_FULL = BACKGROUND_TASK_TARGETS_BASE + [
    "app.services.plugins.plugin_mcp_service.create_task_with_error_logging",
    "app.services.sessions.session_service.create_task_with_error_logging",
    "app.services.tasks.input_task_service.create_task_with_error_logging",
    "app.services.tasks.task_comment_service.create_task_with_error_logging",
    "app.services.tasks.task_attachment_service.create_task_with_error_logging",
    "app.utils.create_task_with_error_logging",
    # Route-level import of create_task_with_error_logging (used by auto-execute on task create)
    "app.api.routes.input_tasks.create_task_with_error_logging",
    # rebuild_env_command schedules the rebuild as a background task (agent CLI
    # /rebuild slash command); collect it so the deferred coroutine is captured.
    "app.services.agents.commands.rebuild_env_command.create_task_with_error_logging",
    # usage_intent.py schedules background env activation via create_task_with_error_logging
    # when a suspended environment receives a usage-intent signal.
    "app.services.environments.usage_intent.create_task_with_error_logging",
    # The agent's dashboards_update_tile recomputes the tile in the background
    # and then emits dashboard_tile_updated; collected so tests drain it.
    "app.services.dashboards.tile_tools_service.create_task_with_error_logging",
    # Capability proposals schedule the install runner and the continuation
    # stream fire-and-forget; collected so a test drains them.
    "app.services.addons.capability_proposal_service.create_task_with_error_logging",
]


# ── Importable fixtures (identical across domains) ──────────────────────────

@pytest.fixture(autouse=True)
def patch_asyncio_to_thread():
    """Run asyncio.to_thread synchronously to avoid cross-thread session issues."""
    async def _run_sync(func, /, *args, **kwargs):
        return func(*args, **kwargs)

    with patch("asyncio.to_thread", _run_sync):
        yield


@pytest.fixture(autouse=True)
def setup_default_credentials(request, client, superuser_token_headers):
    """Create a default anthropic AI credential so create_environment validation passes.

    Autouse across the domains that import it, but **opt-out per file**: a test
    module that never creates an agent/environment (pure-CRUD suites such as
    ``test_credentials.py``, ``test_credentials_sharing.py``,
    ``test_ai_credentials.py``) can set the module-level flag::

        NEEDS_DEFAULT_CREDENTIALS = False

    to skip the two-call credential setup (create + set-default + encryption) on
    every test. The flag defaults to True, so files that don't set it keep the
    original behavior — no churn for the ~13 other conftests that import this
    fixture.
    """
    needs = getattr(request.module, "NEEDS_DEFAULT_CREDENTIALS", True)
    if not needs:
        yield None
        return
    yield create_default_ai_credential(client, superuser_token_headers)


# ── Classifier provider guard (routing tests cannot reach a real model) ─────
#
# `AgentClassifier.classify` is the single classifier behind every routing
# consumer (Channel Pass 1 / Pass 2, App MCP Stage 1, Identity Stage 2), and it
# calls a REAL provider cascade unless a test stubs it. The test environment has
# a live, configured cascade (`get_provider_manager().is_available()` is True in
# the container), so "unstubbed" means "dials out", not "fails fast".
#
# It has already cost a run: a Phase-5 measurement exhausted a Gemini quota, and
# the resulting 429s read as an unrelated suite going red — the failure mode
# that teaches people to re-run instead of investigate.
#
# The guard is installed globally (see the `block_llm_provider` autouse fixture
# in `tests/conftest.py`) at the classifier's own provider seam, so a test that
# forgets to stub fails with an explanation instead of making a network call —
# in a domain nobody has thought to protect yet as much as in this one.
#
# **Scope, stated precisely because it is narrower than it looks.** This patches
# ONE name: `agent_classifier.get_provider_manager`. The classifier is guardable
# by a single patch only because Phase 5 gave it that wrapper. The other twelve
# AI functions (`title_generator`, `description_generator`, `agent_generator`,
# `router_trigger_prompt_generator`, ...) each do
# `from .provider_manager import get_provider_manager` at import time, so they
# hold their own binding and patching the source module is a no-op for them —
# `AIFunctionsService.generate_router_trigger_prompt` in particular is still
# documented as reaching a live provider if a test lets it (use
# `tests.utils.routing.patched_trigger_prompt_draft`). The single chokepoint
# that would cover all of them is `ProviderManager.generate_content`; extending
# the guard there is a strictly larger change than this one, because it would
# turn every currently-unstubbed AI-function test red at once and needs a
# full-suite run to size. Deliberately not done here.


class UnstubbedLLMProvider(BaseException):
    """Raised when a test reaches the classifier's real provider cascade.

    **Deliberately a `BaseException`, not an `Exception`.** Every caller on the
    routing path swallows `Exception` by design so a router outage cannot 500 a
    webhook (`ChannelRoutingService._route_installed`'s
    ``except Exception ... # noqa: BLE001``, and `AgentClassifier.classify`'s
    own catch-all). An `Exception` here would therefore be caught by the code
    under test, recorded as a routing error, and reported to the test as an
    ordinary no-match — the failure would be invisible, which is the exact
    condition this guard exists to end. `BaseException` passes straight through
    those handlers to the test runner.
    """


#: Shown when the guard fires. Names the fix, because the person reading it is
#: usually writing a new test rather than debugging this one.
UNSTUBBED_LLM_MESSAGE = (
    "Test reached the REAL LLM provider through AgentClassifier.classify. "
    "Tests must never call a model: it needs network, costs money, and makes "
    "the suite fail on somebody else's quota. Stub it — "
    "`patched_routing_externals(classify_result=...)` / `(classify_no_match=True)` "
    "or `post_channel_message(classify_result=...)` from tests.utils.routing "
    "for the classifier boundary, or patch "
    "`app.services.routing.agent_classifier.get_provider_manager` yourself if "
    "the test needs the real render/parse path to run."
)

#: The classifier's provider seam. Patched (rather than `AgentClassifier
#: .classify`) so tests that legitimately stub `classify` are untouched, and so
#: the guard fires at the last point before the network.
CLASSIFIER_PROVIDER_TARGET = "app.services.routing.agent_classifier.get_provider_manager"


def refuse_llm_provider(*args, **kwargs):
    """Patch target for the provider seam — always raises."""
    raise UnstubbedLLMProvider(UNSTUBBED_LLM_MESSAGE)


@contextmanager
def blocked_llm_provider():
    """Make the classifier's provider cascade unreachable for the duration."""
    with patch(CLASSIFIER_PROVIDER_TARGET, refuse_llm_provider):
        yield


# ── Context managers (for parameterized conftest fixtures) ──────────────────

@contextmanager
def patched_create_sessions(db, targets=None):
    """Patch create_session at the given import sites to return a NonClosingSessionProxy.

    Args:
        db: The test database session.
        targets: List of dotted module paths to patch. Defaults to CREATE_SESSION_TARGETS_BASE.
    """
    if targets is None:
        targets = CREATE_SESSION_TARGETS_BASE
    factory = lambda: NonClosingSessionProxy(db)
    with ExitStack() as stack:
        for target in targets:
            stack.enter_context(patch(target, factory))
        yield


@contextmanager
def patched_background_tasks(targets=None):
    """Collect background tasks for deferred execution.

    Replaces create_task_with_error_logging at the given import sites so that
    fire-and-forget coroutines are captured instead of scheduled.

    Args:
        targets: List of dotted module paths to patch. Defaults to BACKGROUND_TASK_TARGETS_BASE.
    """
    if targets is None:
        targets = BACKGROUND_TASK_TARGETS_BASE
    collector = BackgroundTaskCollector()
    set_collector(collector)
    try:
        with ExitStack() as stack:
            for target in targets:
                stack.enter_context(patch(target, collector))
            yield
    finally:
        # Also on a failing test or a drain that raised: whatever is still
        # pending would otherwise be dropped unclosed.
        collector.cleanup()
        set_collector(None)


@contextmanager
def dropped_background_tasks(targets=None):
    """Reproduce ``create_task_with_error_logging``'s **drop** path.

    The collector above is the "it ran" fixture: it captures the coroutine so a
    test can drain it. This is the other outcome, and nothing could reach it
    before. When the helper is called from a sync worker thread and the
    cross-thread hand-off to the event loop fails, it logs, closes the
    coroutine and calls ``on_drop`` — the work never happens. Most callers pass
    no ``on_drop`` because losing the work is tolerable; at least one caller's
    whole reason for passing one is that it is not, and that branch was
    unreachable from the suite, so deleting the ``on_drop=`` argument left every
    test green while the durable record it exists to write stopped being
    written.

    Faithful to the real helper rather than approximating it: close first, then
    call ``on_drop`` — the same order and the same "must not raise" contract.

    Yields the list of dropped task names, so a test can assert the drop
    happened rather than inferring it from its consequences.
    """
    if targets is None:
        targets = BACKGROUND_TASK_TARGETS_BASE

    dropped: list[str] = []

    def _drop(coro, task_name="background_task", on_drop=None):
        coro.close()
        dropped.append(task_name)
        if on_drop is not None:
            on_drop()
        return None

    with ExitStack() as stack:
        for target in targets:
            stack.enter_context(patch(target, _drop))
        yield dropped


@contextmanager
def patched_storage_dirs(tmp_path_factory):
    """Redirect bundle, app-data and skill storage roots to a tmp tree.

    Without this, ``PublishService.publish`` and
    ``AppDataService.get_or_create_volume`` create real directories under
    ``settings.BUNDLE_STORAGE_DIR`` and ``settings.APP_DATA_STORAGE_DIR``, and
    every skills-marketplace sync writes archive snapshots under
    ``settings.SKILL_STORAGE_DIR``. Those roots are bind-mounted from the host
    (``backend/data/...``), so every test run would leave folders there. A
    function-scoped ``patched_skill_storage`` nests inside this and wins.
    """
    tmp = tmp_path_factory.mktemp("storage")
    app_data = tmp / "app-data"
    bundles = tmp / "bundles"
    skills = tmp / "skills"
    app_data.mkdir()
    bundles.mkdir()
    skills.mkdir()
    with (
        patch.object(settings, "APP_DATA_STORAGE_DIR", str(app_data)),
        patch.object(settings, "BUNDLE_STORAGE_DIR", str(bundles)),
        patch.object(settings, "SKILL_STORAGE_DIR", str(skills)),
        patch.object(settings, "HOST_APP_DATA_DIR", None),
    ):
        yield


@contextmanager
def patched_external_services(
    mock_ai_functions=False,
    mock_a2a_skills=False,
):
    """Mock external service calls (OAuth refresh, Socket.IO, optionally LLM/A2A).

    Always patches: credentials refresh, Socket.IO connector.
    Optionally patches: AIFunctionsService.is_available, generate_a2a_skills.
    """
    with ExitStack() as stack:
        stack.enter_context(patch(
            "app.services.credentials.credentials_service.CredentialsService.refresh_expiring_credentials_for_agent",
            new=AsyncMock(return_value=False),
        ))
        stack.enter_context(patch(
            "app.services.events.event_service.socketio_connector",
            StubSocketIOConnector(),
        ))
        if mock_ai_functions:
            stack.enter_context(patch(
                "app.services.ai_functions.ai_functions_service.AIFunctionsService.is_available",
                return_value=False,
            ))
        if mock_a2a_skills:
            stack.enter_context(patch(
                "app.services.agents.agent_service.generate_a2a_skills",
                return_value=[],
            ))
        yield


# ── Helper functions ────────────────────────────────────────────────────────

def setup_environment_adapter(tmp_path_factory, *, persistent_adapter=False, extra_template_dirs=None):
    """Create and configure a test environment lifecycle manager.

    Sets up temp directories with a minimal docker-compose template and installs
    the lifecycle manager as the EnvironmentService singleton.

    FS seam — ENV_INSTANCES_DIR alignment:
      ``PublishService._assert_workspace_readable`` resolves the publisher env
      workspace from ``Path(settings.ENV_INSTANCES_DIR) / env_id / "app/workspace"``.
      Without alignment, this differs from ``lm.instances_dir`` (the tmp dir used
      by the lifecycle manager) and every publish through an active-env install hits
      the fail-loud 400.  This function now:
        1. Creates ``app/workspace`` inside the template dir so ``_copy_template``
           populates it for every new env instance (mirrors the real template).
        2. Patches ``settings.ENV_INSTANCES_DIR`` to ``str(instances_dir)`` for the
           duration of the test, storing the stopper on ``lm._env_instances_dir_patcher``
           so ``teardown_environment_adapter`` can undo it.

    Args:
        tmp_path_factory: pytest tmp_path_factory fixture.
        persistent_adapter: If True, reuses a single adapter instance (available
            as lm._test_adapter) so tests can inspect call history.
        extra_template_dirs: Additional subdirectories to create inside the template
            (e.g. ["app/core"]).

    Returns:
        The configured EnvironmentLifecycleManager.
        Caller must call teardown_environment_adapter() after the test.
    """
    tmp = tmp_path_factory.mktemp("env")
    templates_dir = tmp / "templates"
    instances_dir = tmp / "instances"
    templates_dir.mkdir()
    instances_dir.mkdir()

    template_dir = templates_dir / settings.DEFAULT_AGENT_ENV_NAME
    template_dir.mkdir(parents=True)
    (template_dir / "docker-compose.template.yml").write_text(
        "version: '3'\nservices:\n  agent:\n    image: test\n    ports:\n      - '${AGENT_PORT}:8000'\n"
    )

    # Create app/workspace inside the template so _copy_template populates it for
    # every new env instance.  The real template (python-env-advanced) ships this
    # directory; without it the publish pre-flight (_assert_workspace_readable)
    # raises a 400 for every test that publishes through an active-env install.
    (template_dir / "app" / "workspace").mkdir(parents=True, exist_ok=True)

    # Create shared app_core_base/core directory (used during rebuild)
    app_core_base_dir = templates_dir / APP_CORE_BASE_DIR_NAME / "core"
    app_core_base_dir.mkdir(parents=True)
    # Mirror the real core's token-file reader: an instance core without it is
    # treated as outdated, and start/activate would replace it every time.
    (app_core_base_dir / "agent_token.py").write_text("")

    if extra_template_dirs:
        for d in extra_template_dirs:
            (template_dir / d).mkdir(parents=True, exist_ok=True)

    lm = EnvironmentLifecycleManager()
    lm.templates_dir = templates_dir
    lm.instances_dir = instances_dir

    if persistent_adapter:
        adapter = EnvironmentTestAdapter()
        def _test_get_adapter(environment):
            return adapter
        lm.get_adapter = _test_get_adapter
        lm._test_adapter = adapter
    else:
        def _test_get_adapter(environment):
            return EnvironmentTestAdapter()
        lm.get_adapter = _test_get_adapter

    EnvironmentService._lifecycle_manager = lm

    # Align settings.ENV_INSTANCES_DIR with the tmp instances dir so that
    # PublishService (which reads settings.ENV_INSTANCES_DIR directly) resolves
    # workspace paths to the same location as the lifecycle manager.
    instances_dir_patcher = patch.object(settings, "ENV_INSTANCES_DIR", str(instances_dir))
    instances_dir_patcher.start()
    lm._env_instances_dir_patcher = instances_dir_patcher  # stored for teardown

    return lm


def teardown_environment_adapter():
    """Reset the environment service singleton and undo ENV_INSTANCES_DIR patch."""
    lm = EnvironmentService._lifecycle_manager
    if lm is not None:
        patcher = getattr(lm, "_env_instances_dir_patcher", None)
        if patcher is not None:
            patcher.stop()
    EnvironmentService._lifecycle_manager = None


def create_default_ai_credential(client, superuser_token_headers):
    """Create a default anthropic AI credential for tests."""
    return create_random_ai_credential(
        client, superuser_token_headers,
        credential_type="anthropic",
        api_key="sk-ant-api03-test-default-key",
        name="test-default-credential",
        set_default=True,
    )
