"""
Unit tests for the OpenCode 2 ACP transport and the adapter's turn handling.

A fake ``opencode acp`` (``tests/stubs/fake_opencode_acp.py``, standard library
only, no provider, no model) speaks JSON-RPC over stdio. It is put on ``PATH``
as ``opencode`` so ``OpenCodeAdapter`` spawns it exactly as it would spawn the
real engine. Covered:

- ``AcpClient``: request/response, errors, notification ordering, inbound
  requests it does not serve answered ``-32601`` (``fs/*``), process-group
  stop with SIGKILL fallback and the orphan reap;
- spawning: the first-spawn lock across modes, early-exit retry;
- sessions (plan §1): no id → ``session/new``; an id without the ``acp``
  marker → no ``session/load``, ``session/new`` + ``engine_session_reset``
  (``pre_acp_session``); with the marker → ``session/load``, replay dropped;
  a failed load → ``session/new`` + reset (``load_failed``); every event that
  carries a session id carries ``metadata.session_protocol == "acp"``;
- turns: §5 usage metadata on DONE / INTERRUPTED, cost growth per session,
  the deny re-prompt (≤ 3), a question held across backend turns, interrupt.

Pure helpers (``_turn_cost``, ``build_turn_metadata``) are in
``test_turn_usage_metadata.py``; inbound gating in ``test_opencode_session_filter.py``.

Run: docker compose exec backend python -m pytest tests/unit/test_opencode_acp_client.py -q
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

# sys.path to app_core_base is set by tests/unit/conftest.py
from core.server import runtime_manifest
from core.server.active_session_manager import active_session_manager
from core.server.adapters import opencode_sdk_adapter as osa
from core.server.adapters.acp_client import (
    METHOD_NOT_FOUND,
    AcpClient,
    AcpError,
    AcpProcessExited,
    _read_proc_stat,
)
from core.server.adapters.base import SDKConfig, SDKEventType
from core.server.adapters.opencode_event_transformer import OPENCODE_QUESTION_REQUEST_ID_KEY

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="process-group and /proc semantics")

FAKE_ACP = Path(__file__).parents[1] / "stubs" / "fake_opencode_acp.py"
MODEL = "anthropic/claude-test"


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------

class FakeEngine:
    """Scenario + log files of the fake engine."""

    def __init__(self, root: Path):
        self.root = root
        self.scenario_path = root / "scenario.json"
        self.log_path = root / "acp_log.jsonl"
        self.set({})

    def set(self, scenario: dict) -> None:
        self.scenario_path.write_text(json.dumps(scenario), encoding="utf-8")

    def entries(self) -> list[dict]:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text().splitlines() if line.strip()]

    def received(self, method: str | None = None) -> list[dict]:
        msgs = [e["recv"] for e in self.entries() if "recv" in e]
        if method is None:
            return msgs
        return [m for m in msgs if m.get("method") == method]

    def responses_to(self, request_id: int) -> list[dict]:
        return [m for m in self.received() if "method" not in m and m.get("id") == request_id]

    def events(self, name: str) -> list[dict]:
        return [e for e in self.entries() if e.get("event") == name]


@pytest.fixture
def engine(tmp_path, monkeypatch) -> FakeEngine:
    fake = FakeEngine(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    launcher = bin_dir / "opencode"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_ACP}" "$@"\n', encoding="utf-8")
    launcher.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_ACP_SCENARIO", str(fake.scenario_path))
    monkeypatch.setenv("FAKE_ACP_LOG", str(fake.log_path))
    monkeypatch.delenv("DUMP_LLM_SESSION", raising=False)

    # Everything the adapter writes goes under tmp_path.
    config_dir = tmp_path / "core_opencode"
    for mode in ("building", "conversation"):
        (config_dir / mode).mkdir(parents=True)
        (config_dir / mode / "opencode.json").write_text(json.dumps({"model": MODEL}), encoding="utf-8")
    monkeypatch.setattr(osa, "OPENCODE_CONFIG_DIR", config_dir)
    monkeypatch.setattr(osa, "OPENCODE_RUNTIME_DIR_TEMPLATE", str(tmp_path / "runtime_{mode}"))
    monkeypatch.setattr(osa, "OPENCODE_DB_PATH", tmp_path / "opencode_data" / "opencode.db")
    monkeypatch.setattr(osa, "OPENCODE_MCP_SETTLE_S", 0)
    monkeypatch.setattr(osa, "_spawn_lock", None)

    manifest = tmp_path / "image-manifest.json"
    manifest.write_text(json.dumps({"schema": 1, "image_version": "2.0.0", "opencode": "2.2.5"}), encoding="utf-8")
    monkeypatch.setattr(runtime_manifest, "IMAGE_MANIFEST_PATH", manifest)
    runtime_manifest.reset_cache_for_tests()
    yield fake
    runtime_manifest.reset_cache_for_tests()


def _adapter(tmp_path: Path) -> osa.OpenCodeAdapter:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return osa.OpenCodeAdapter(SDKConfig(
        adapter_id="opencode/anthropic", adapter_type="opencode",
        provider="anthropic", workspace_dir=str(workspace),
    ))


async def _turn(adapter, message="hi", *, session_id=None, session_protocol=None, mode="conversation", on_event=None) -> list:
    events = []
    async for event in adapter.send_message_stream(
        message=message,
        session_id=session_id,
        backend_session_id="backend-1",
        system_prompt="You are a test agent.",
        mode=mode,
        session_protocol=session_protocol,
    ):
        events.append(event)
        if on_event is not None:
            await on_event(event)
    return events


def _run(coro_factory, adapter):
    async def _main():
        try:
            return await asyncio.wait_for(coro_factory(), timeout=60)
        finally:
            await adapter.stop()
    return asyncio.run(_main())


def _of(events, event_type):
    return [e for e in events if e.type == event_type]


def _terminal(events):
    terminal = [e for e in events if e.type in (SDKEventType.DONE, SDKEventType.ERROR, SDKEventType.INTERRUPTED)]
    assert len(terminal) == 1, [(e.type, e.content) for e in events]
    return terminal[0]


def _text(events) -> str:
    return "".join(e.content for e in _of(events, SDKEventType.ASSISTANT))


# ===========================================================================
# AcpClient on its own
# ===========================================================================

class TestAcpClient:
    def _client(self, notifications: list, requests: list) -> AcpClient:
        def on_request(request_id, method, params):
            requests.append((request_id, method))
            return False

        return AcpClient(
            [sys.executable, str(FAKE_ACP)],
            env=dict(os.environ), cwd="/tmp",
            on_notification=lambda method, params: notifications.append((method, params)),
            on_request=on_request,
        )

    def test_request_response_and_error(self, engine):
        notifications, requests = [], []
        client = self._client(notifications, requests)

        async def _go():
            await client.start()
            try:
                init = await client.request("initialize", {"protocolVersion": 1}, timeout=10)
                with pytest.raises(AcpError) as exc:
                    await client.request("no/such_method", {}, timeout=10)
                return init, exc.value
            finally:
                await client.stop(2)

        init, err = asyncio.run(_go())
        assert init["agentInfo"]["version"] == "2.2.5"
        assert err.code == METHOD_NOT_FOUND
        assert engine.received("initialize")[0]["params"] == {"protocolVersion": 1}

    def test_notifications_before_a_response_are_delivered_first(self, engine):
        """Ordering is what lets session/load drop its replay by the load's lifetime."""
        notifications, requests = [], []
        client = self._client(notifications, requests)

        async def _go():
            await client.start()
            try:
                result = await client.request("notify_then_answer", {}, timeout=10)
                return result, list(notifications)
            finally:
                await client.stop(2)

        result, seen_at_answer = asyncio.run(_go())
        assert result == {"ok": True}
        assert [p["n"] for _, p in seen_at_answer] == [0, 1, 2]

    def test_unserved_inbound_request_is_answered_method_not_found(self, engine):
        """fs/* (and terminal/*): OpenCode writes the file itself on -32601."""
        notifications, requests = [], []
        client = self._client(notifications, requests)

        async def _go():
            await client.start()
            try:
                return await client.request("echo_inbound", {}, timeout=10)
            finally:
                await client.stop(2)

        result = asyncio.run(_go())
        assert requests == [(902, "fs/write_text_file")]
        assert result["client_answer"]["error"]["code"] == METHOD_NOT_FOUND

    def test_requests_after_the_process_is_gone_fail(self, engine):
        notifications, requests = [], []
        client = self._client(notifications, requests)

        async def _go():
            await client.start()
            await client.stop(2)
            with pytest.raises(AcpProcessExited):
                await client.request("initialize", {}, timeout=5)
            return client.alive

        assert asyncio.run(_go()) is False

    def test_stop_kills_the_process_group_and_reaps_the_orphan(self, engine, tmp_path):
        """SIGTERM ignored → SIGKILL to the group; the orphaned engine child is reaped."""
        sleep_bin = shutil.which("sleep")
        assert sleep_bin
        child_bin = tmp_path / "bin" / "opencode-serve"
        child_bin.symlink_to(sleep_bin)
        engine.set({"ignore_sigterm": True, "grandchild": [str(child_bin), "300"]})
        notifications, requests = [], []
        client = self._client(notifications, requests)

        async def _go():
            await client.start()
            await client.request("initialize", {}, timeout=10)
            started = time.monotonic()
            await client.stop(0.5)
            return time.monotonic() - started, client.returncode

        elapsed, returncode = asyncio.run(_go())
        assert returncode == -9  # SIGTERM was ignored, SIGKILL ended it
        assert elapsed >= 0.5
        child_pid = engine.events("grandchild")[0]["child_pid"]
        stat = _read_proc_stat(child_pid)
        try:
            assert stat is None, f"engine child left behind: {stat}"
        finally:
            if stat is not None:
                try:
                    os.kill(child_pid, 9)
                    os.waitpid(child_pid, 0)
                except (ProcessLookupError, ChildProcessError):
                    pass


# ===========================================================================
# Spawning
# ===========================================================================

class TestSpawn:
    def test_engine_runs_with_its_runtime_config_and_db_dir(self, engine, tmp_path):
        adapter = _adapter(tmp_path)

        events = _run(lambda: _turn(adapter), adapter)

        assert _terminal(events).type == SDKEventType.DONE
        # A missing DB parent kills the real engine silently.
        assert (tmp_path / "opencode_data").is_dir()
        runtime_config = json.loads((tmp_path / "runtime_conversation" / "opencode.json").read_text())
        assert runtime_config["model"] == MODEL
        assert (tmp_path / "runtime_conversation" / "AGENTS.md").read_text() == "You are a test agent."
        init = engine.received("initialize")[0]["params"]
        assert init["clientCapabilities"] == {"elicitation": {"form": {}}}

    def test_an_engine_that_exits_during_start_is_retried(self, engine, tmp_path):
        engine.set({"exit_first_n": 2, "counter_file": str(tmp_path / "spawns")})
        adapter = _adapter(tmp_path)

        events = _run(lambda: _turn(adapter), adapter)

        assert _terminal(events).type == SDKEventType.DONE
        assert len(engine.events("early_exit")) == 2
        assert len(engine.events("start")) == 1

    def test_first_spawns_of_both_modes_are_serialised(self, engine, tmp_path):
        """Concurrent first starts on a fresh database lose one start in two."""
        engine.set({"init_delay": 0.4})
        building, conversation = _adapter(tmp_path), _adapter(tmp_path)

        async def _both():
            try:
                return await asyncio.wait_for(asyncio.gather(
                    _turn(building, mode="building"), _turn(conversation, mode="conversation"),
                ), timeout=60)
            finally:
                await building.stop()
                await conversation.stop()

        results = asyncio.run(_both())

        assert all(_terminal(events).type == SDKEventType.DONE for events in results)
        starts = sorted(e["t"] for e in engine.events("start"))
        initialized = sorted(e["t"] for e in engine.events("initialized"))
        assert len(starts) == 2
        # The second engine starts only after the first answered initialize.
        assert starts[1] >= initialized[0]

    def test_an_engine_older_than_opencode_2_is_refused(self, engine, tmp_path):
        """Plan §4 guard: agentInfo.version major < 2 → ERROR with the rebuild text, no session."""
        engine.set({"agent_version": "1.19.3"})
        adapter = _adapter(tmp_path)

        events = _run(lambda: _turn(adapter), adapter)

        terminal = _terminal(events)
        assert terminal.type == SDKEventType.ERROR
        assert terminal.error_type == "OpenCodeVersionUnsupported"
        assert terminal.content == osa.OPENCODE_UNSUPPORTED_MESSAGE
        assert terminal.content == (
            "This environment runs an image from before OpenCode 2. "
            "Rebuild it from Admin → Agent Environments."
        )
        assert engine.received("session/new") == []
        assert engine.received("session/load") == []


# ===========================================================================
# Sessions: new / reset / load (plan §1)
# ===========================================================================

class TestSessionProtocol:
    def test_no_session_id_creates_a_session_and_marks_every_event(self, engine, tmp_path):
        adapter = _adapter(tmp_path)

        events = _run(lambda: _turn(adapter), adapter)

        assert events[0].type == SDKEventType.SESSION_CREATED
        new_id = events[0].session_id
        assert new_id.startswith("ses_new_")
        assert engine.received("session/load") == []
        session_new = engine.received("session/new")[0]["params"]
        assert session_new == {"cwd": adapter.workspace_dir, "mcpServers": []}
        assert not [e for e in events if e.type == SDKEventType.SYSTEM and e.subtype == "engine_session_reset"]
        with_id = [e for e in events if e.session_id]
        assert with_id and all(e.metadata.get("session_protocol") == "acp" for e in with_id)
        assert "Hello from fake" in _text(events)

    def test_an_id_without_the_marker_is_never_loaded(self, engine, tmp_path):
        """A 1.x-origin session starts fresh: session/new + engine_session_reset."""
        engine.set({"known_sessions": ["ses_from_1x"]})
        adapter = _adapter(tmp_path)

        events = _run(lambda: _turn(adapter, session_id="ses_from_1x", session_protocol=None), adapter)

        assert engine.received("session/load") == []
        assert len(engine.received("session/new")) == 1
        reset = events[0]
        assert reset.type == SDKEventType.SYSTEM
        assert reset.subtype == "engine_session_reset"
        assert reset.session_id.startswith("ses_new_")
        assert reset.metadata == {
            "session_protocol": "acp",
            "previous_session_id": "ses_from_1x",
            "reason": "pre_acp_session",
        }
        # The reset replaces session_created; the turn continues on the new id.
        assert _of(events, SDKEventType.SESSION_CREATED) == []
        assert _terminal(events).session_id == reset.session_id
        assert engine.received("session/prompt")[0]["params"]["sessionId"] == reset.session_id

    def test_a_marked_id_is_loaded_and_its_replay_dropped(self, engine, tmp_path):
        engine.set({"known_sessions": ["ses_acp_1"]})
        adapter = _adapter(tmp_path)

        async def _two_turns():
            first = await _turn(adapter, session_id="ses_acp_1", session_protocol="acp")
            second = await _turn(adapter, session_id="ses_acp_1", session_protocol="acp")
            return first, second

        first, second = _run(_two_turns, adapter)

        loads = engine.received("session/load")
        assert len(loads) == 1, "a session live in this process is not loaded again"
        assert loads[0]["params"] == {"sessionId": "ses_acp_1", "cwd": adapter.workspace_dir, "mcpServers": []}
        assert engine.received("session/new") == []
        assert first[0].type == SDKEventType.SESSION_RESUMED
        assert first[0].session_id == "ses_acp_1"
        assert "OLD REPLAY" not in _text(first) + _text(second)
        assert "Hello from fake" in _text(first)

    def test_a_failed_load_falls_back_to_a_new_session(self, engine, tmp_path):
        adapter = _adapter(tmp_path)  # no known sessions: load answers -32602

        events = _run(lambda: _turn(adapter, session_id="ses_gone", session_protocol="acp"), adapter)

        assert len(engine.received("session/load")) == 1
        reset = events[0]
        assert reset.subtype == "engine_session_reset"
        assert reset.metadata["reason"] == "load_failed"
        assert reset.metadata["previous_session_id"] == "ses_gone"
        assert reset.metadata["session_protocol"] == "acp"
        assert _terminal(events).type == SDKEventType.DONE


# ===========================================================================
# Turns: usage metadata, cost, deny re-prompt, question, interrupt
# ===========================================================================

class TestTurnMetadata:
    def test_done_carries_the_usage_metadata(self, engine, tmp_path):
        engine.set({"prompt": {"cost_step": 0.02, "usage": {
            "inputTokens": 120, "outputTokens": 30, "totalTokens": 150, "cachedReadTokens": 50, "thoughtTokens": 7,
        }}})
        adapter = _adapter(tmp_path)

        events = _run(lambda: _turn(adapter), adapter)

        done = _terminal(events)
        assert done.type == SDKEventType.DONE
        meta = done.metadata
        assert meta["usage"] == {"input": 120, "output": 30, "cache_read": 50, "cache_write": 0, "reasoning": 7}
        assert meta["cost_usd"] == pytest.approx(0.02)
        assert meta["cost_source"] == "reported"
        assert meta["model"] == MODEL
        assert meta["engine"] == "opencode"
        assert meta["engine_version"] == "2.2.5"
        assert meta["image_version"] == "2.0.0"
        assert isinstance(meta["duration_ms"], int)
        assert meta["num_turns"] is None
        assert meta["stop_reason"] == "end_turn"
        assert meta["session_protocol"] == "acp"

    def test_cost_is_the_growth_of_the_running_total(self, engine, tmp_path):
        engine.set({"prompt": {"cost_step": 0.02}})
        adapter = _adapter(tmp_path)

        async def _two():
            first = await _turn(adapter)
            sid = first[0].session_id
            engine.set({"prompt": {"cost_step": 0.03}})
            second = await _turn(adapter, session_id=sid, session_protocol="acp")
            engine.set({"prompt": {}})  # no usage_update: the total did not move
            third = await _turn(adapter, session_id=sid, session_protocol="acp")
            return first, second, third

        first, second, third = _run(_two, adapter)

        assert _terminal(first).metadata["cost_usd"] == pytest.approx(0.02)
        assert _terminal(second).metadata["cost_usd"] == pytest.approx(0.03)
        assert _terminal(third).metadata["cost_usd"] is None
        assert _terminal(third).metadata["cost_source"] is None

    def test_first_turn_after_a_load_in_a_new_process_has_no_cost(self, engine, tmp_path):
        engine.set({"known_sessions": ["ses_acp_1"], "prompt": {"cost_step": 0.5}})
        adapter = _adapter(tmp_path)

        async def _two():
            first = await _turn(adapter, session_id="ses_acp_1", session_protocol="acp")
            second = await _turn(adapter, session_id="ses_acp_1", session_protocol="acp")
            return first, second

        first, second = _run(_two, adapter)

        # The loaded total (7.0) was never read by this process: no baseline.
        assert _terminal(first).metadata["cost_usd"] is None
        assert _terminal(second).metadata["cost_usd"] == pytest.approx(0.5)


class TestExceptionPathUsage:
    """An exception event carries the usage gathered so far; the baseline moves."""

    def test_exception_after_a_deny_reprompt_carries_the_usage_and_moves_the_baseline(
        self, engine, tmp_path, monkeypatch,
    ):
        engine.set({"prompt": {"mode": "deny", "deny_times": 1, "cost_step": 0.02}})
        adapter = _adapter(tmp_path)
        real_start = osa.OpenCodeAdapter._start_prompt
        calls = {"n": 0}

        def _failing_start(self, run, text):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("boom on the re-prompt")
            return real_start(self, run, text)

        async def _two():
            monkeypatch.setattr(osa.OpenCodeAdapter, "_start_prompt", _failing_start)
            first = await _turn(adapter)
            monkeypatch.setattr(osa.OpenCodeAdapter, "_start_prompt", real_start)
            sid = first[0].session_id
            engine.set({"prompt": {"cost_step": 0.03}})
            second = await _turn(adapter, session_id=sid, session_protocol="acp")
            return first, second

        first, second = _run(_two, adapter)

        error = _terminal(first)
        assert error.type == SDKEventType.ERROR
        # The first prompt (cancelled by the deny) reported its usage before the failure.
        assert error.metadata["usage"]["input"] == 10
        assert error.metadata["usage"]["output"] == 5
        assert error.metadata["engine"] == "opencode"
        # The next turn's cost is its own, not including the failed turn's.
        done = _terminal(second)
        assert done.type == SDKEventType.DONE
        assert done.metadata["cost_usd"] == pytest.approx(0.03)
        assert done.metadata["usage"]["input"] == 10

    def test_a_terminal_event_clears_the_run_usage(self, engine, tmp_path):
        adapter = _adapter(tmp_path)
        run = osa._PromptRun(
            session_id="s", client=None, generation=0, cost_baseline=0.5, transformer=None,
        )
        run.usage = {"input": 1}
        adapter._cost_latest["s"] = 0.75

        meta = adapter._error_metadata(run, time.monotonic())

        assert meta["cost_usd"] == pytest.approx(0.25)
        assert run.usage is None
        assert run.cost_baseline == 0.75
        # A second consumption reports neither usage nor cost again.
        again = adapter._error_metadata(run, time.monotonic())
        assert again["cost_usd"] is None
        assert set(again["usage"].values()) == {None}

    def test_error_metadata_without_a_run_has_no_usage(self, engine, tmp_path):
        adapter = _adapter(tmp_path)

        meta = adapter._error_metadata(None, time.monotonic())

        assert set(meta["usage"].values()) == {None}
        assert meta["engine"] == "opencode"


class TestDenyReprompt:
    def test_a_denied_ask_reprompts_and_the_turn_finishes(self, engine, tmp_path):
        engine.set({"prompt": {"mode": "deny", "deny_times": 1}})
        adapter = _adapter(tmp_path)

        events = _run(lambda: _turn(adapter), adapter)

        prompts = engine.received("session/prompt")
        assert len(prompts) == 2
        assert prompts[1]["params"]["prompt"] == [{"type": "text", "text": osa.OPENCODE_DENY_REPROMPT_TEXT}]
        assert engine.responses_to(901)[0]["result"] == {"outcome": {"outcome": "selected", "optionId": "reject"}}
        asked = [e for e in events if e.type == SDKEventType.SYSTEM and e.subtype == "permission_asked"]
        assert len(asked) == 1
        done = _terminal(events)
        assert done.type == SDKEventType.DONE
        # One backend turn spanning two prompts: usage is summed.
        assert done.metadata["usage"]["input"] == 20
        assert done.metadata["usage"]["output"] == 10

    def test_reprompts_stop_after_three(self, engine, tmp_path):
        engine.set({"prompt": {"mode": "deny"}})
        adapter = _adapter(tmp_path)

        events = _run(lambda: _turn(adapter), adapter)

        assert len(engine.received("session/prompt")) == 1 + osa.OPENCODE_DENY_REPROMPT_LIMIT == 4
        end = _terminal(events)
        assert end.type == SDKEventType.INTERRUPTED
        assert end.metadata["reason"] == "engine_cancelled"
        assert end.metadata["stop_reason"] == "cancelled"
        assert end.metadata["usage"]["input"] == 40


class TestQuestionIsHeldAcrossTurns:
    def test_the_next_message_answers_the_open_elicitation(self, engine, tmp_path):
        engine.set({"prompt": {"mode": "question"}})
        adapter = _adapter(tmp_path)

        async def _two():
            first = await _turn(adapter)
            sid = first[0].session_id
            second = await _turn(adapter, "Blue", session_id=sid, session_protocol="acp")
            return first, second

        first, second = _run(_two, adapter)

        ask = [e for e in first if e.type == SDKEventType.TOOL_USE]
        assert [e.tool_name for e in ask] == ["askuserquestion"]
        done = _terminal(first)
        assert done.type == SDKEventType.DONE
        assert done.metadata["stop_reason"] == "question"
        assert done.metadata[OPENCODE_QUESTION_REQUEST_ID_KEY] == "900"
        # The prompt has not answered yet: no usage known for this backend turn.
        assert set(done.metadata["usage"].values()) == {None}
        assert done.metadata["engine"] == "opencode"

        # Second backend turn: no new prompt, the open request is answered.
        assert second[0].type == SDKEventType.SESSION_RESUMED
        assert len(engine.received("session/prompt")) == 1
        assert engine.responses_to(900)[0]["result"] == {"action": "accept", "content": {"q0": "Blue"}}
        assert 'Got: {"action": "accept", "content": {"q0": "Blue"}}' in _text(second)
        assert _terminal(second).metadata["stop_reason"] == "end_turn"


class TestInterrupt:
    def test_interrupt_cancels_the_prompt(self, engine, tmp_path):
        engine.set({"prompt": {"mode": "hang", "usage": None}})
        adapter = _adapter(tmp_path)

        async def _interrupt_on_text(event):
            if event.type == SDKEventType.ASSISTANT:
                assert await active_session_manager.request_interrupt(event.session_id) is True

        events = _run(lambda: _turn(adapter, on_event=_interrupt_on_text), adapter)

        assert len(engine.received("session/cancel")) == 1
        end = _terminal(events)
        assert end.type == SDKEventType.INTERRUPTED
        assert end.metadata["reason"] == "interrupt_requested"
        # A mid-stream cancel reports no usage and no cost growth.
        assert set(end.metadata["usage"].values()) == {None}
        assert end.metadata["cost_usd"] is None
        assert end.metadata["engine"] == "opencode"
        assert end.metadata["session_protocol"] == "acp"
