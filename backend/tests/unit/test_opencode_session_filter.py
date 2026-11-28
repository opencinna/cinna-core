"""
Unit tests for OpenCodeAdapter's inbound ACP gating (OpenCode 2).

One ``opencode acp`` process per mode serves every session of that mode, so
its ``session/update`` notifications and inbound requests are demultiplexed
by ``sessionId`` onto the prompt run of that session. Dropped:

- notifications of a previous process (stale generation);
- the ``session/load`` replay (the conversation is already in the backend);
- updates of a session nobody streams (an orphan).

``usage_update`` cost is recorded per session even when no run reads it, so
the next turn's cost growth has a baseline.

End-to-end / API-observable behaviour for orphaned sessions is covered in
``tests/api/agents/sessions/agents_session_delete_interrupt_test.py``; the
replay drop over a real pipe in ``tests/unit/test_opencode_acp_client.py``.

Run: docker compose exec backend python -m pytest tests/unit/test_opencode_session_filter.py -q
"""

import asyncio

import pytest

# sys.path to app_core_base is set by tests/unit/conftest.py
from core.server.adapters.base import SDKConfig
from core.server.adapters.opencode_event_transformer import OpenCodeEventTransformer
from core.server.adapters.opencode_sdk_adapter import OpenCodeAdapter, _PromptRun

SESSION_A = "ses_aaaaaaaa_1111"
SESSION_B = "ses_bbbbbbbb_2222"


class _RecordingClient:
    def __init__(self):
        self.responses: list[tuple] = []

    async def respond(self, request_id, result=None, error=None):
        self.responses.append((request_id, result, error))


@pytest.fixture
def adapter(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ad = OpenCodeAdapter(SDKConfig(
        adapter_id="opencode/anthropic", adapter_type="opencode",
        provider="anthropic", workspace_dir=str(workspace),
    ))
    ad._generation = 3
    return ad


def _run_for(adapter, session_id: str, generation: int | None = None) -> _PromptRun:
    run = _PromptRun(
        session_id=session_id,
        client=_RecordingClient(),  # type: ignore[arg-type]
        generation=adapter._generation if generation is None else generation,
        cost_baseline=None,
        transformer=OpenCodeEventTransformer(adapter.workspace_dir),
    )
    adapter._runs[session_id] = run
    return run


def _update(session_id: str, kind: str = "agent_message_chunk", **extra) -> dict:
    return {"sessionId": session_id, "update": {"sessionUpdate": kind, **extra}}


def _drain(run: _PromptRun) -> list:
    items = []
    while not run.queue.empty():
        items.append(run.queue.get_nowait())
    return items


# ===========================================================================
# session/update notifications
# ===========================================================================

class TestNotificationsReachOnlyTheirSession:
    def test_update_goes_to_its_sessions_run(self, adapter):
        run_a, run_b = _run_for(adapter, SESSION_A), _run_for(adapter, SESSION_B)

        adapter._on_notification(3, "session/update", _update(SESSION_B, text="x"))

        assert _drain(run_a) == []
        assert _drain(run_b) == [("update", {"sessionUpdate": "agent_message_chunk", "text": "x"})]

    def test_update_of_a_session_nobody_streams_is_dropped(self, adapter):
        run_a = _run_for(adapter, SESSION_A)

        adapter._on_notification(3, "session/update", _update("ses_orphan"))

        assert _drain(run_a) == []

    def test_previous_process_generation_is_ignored(self, adapter):
        run_a = _run_for(adapter, SESSION_A)

        adapter._on_notification(2, "session/update", _update(SESSION_A))

        assert _drain(run_a) == []

    def test_run_of_an_older_generation_is_not_fed(self, adapter):
        stale = _run_for(adapter, SESSION_A, generation=2)

        adapter._on_notification(3, "session/update", _update(SESSION_A))

        assert _drain(stale) == []

    def test_other_methods_are_ignored(self, adapter):
        run_a = _run_for(adapter, SESSION_A)

        adapter._on_notification(3, "session/notice", _update(SESSION_A))

        assert _drain(run_a) == []

    @pytest.mark.parametrize("params", [
        {"update": {"sessionUpdate": "agent_message_chunk"}},
        {"sessionId": SESSION_A},
        {"sessionId": SESSION_A, "update": "not a dict"},
        {"sessionId": 42, "update": {}},
    ])
    def test_malformed_params_are_ignored(self, adapter, params):
        run_a = _run_for(adapter, SESSION_A)

        adapter._on_notification(3, "session/update", params)

        assert _drain(run_a) == []


class TestLoadReplayIsDropped:
    def test_updates_while_the_session_is_loading_are_dropped(self, adapter):
        run_a = _run_for(adapter, SESSION_A)
        adapter._loading.add(SESSION_A)

        adapter._on_notification(3, "session/update", _update(SESSION_A, text="old turn"))
        adapter._on_notification(3, "session/update", _update(
            SESSION_A, kind="usage_update", cost={"amount": 9.0, "currency": "USD"},
        ))

        assert _drain(run_a) == []
        # The replay's cost reading is not this process's reading either.
        assert SESSION_A not in adapter._cost_latest

    def test_another_session_is_unaffected_by_a_load(self, adapter):
        run_b = _run_for(adapter, SESSION_B)
        adapter._loading.add(SESSION_A)

        adapter._on_notification(3, "session/update", _update(SESSION_B))

        assert len(_drain(run_b)) == 1


class TestUsageUpdatesAreRecorded:
    def test_cost_amount_is_kept_per_session_without_a_run(self, adapter):
        adapter._on_notification(3, "session/update", _update(
            SESSION_A, kind="usage_update", used=10, size=100, cost={"amount": 0.25, "currency": "USD"},
        ))

        assert adapter._cost_latest == {SESSION_A: 0.25}

    @pytest.mark.parametrize("cost", [None, {"currency": "USD"}, {"amount": True}, {"amount": "1"}])
    def test_unusable_cost_is_not_recorded(self, adapter, cost):
        adapter._on_notification(3, "session/update", _update(SESSION_A, kind="usage_update", cost=cost))

        assert adapter._cost_latest == {}


# ===========================================================================
# Inbound requests
# ===========================================================================

class TestInboundRequests:
    def test_elicitation_and_permission_go_to_the_run(self, adapter):
        run_a = _run_for(adapter, SESSION_A)

        assert adapter._on_request(3, 11, "elicitation/create", {"sessionId": SESSION_A}) is True
        assert adapter._on_request(3, 12, "session/request_permission", {"sessionId": SESSION_A}) is True

        assert _drain(run_a) == [
            ("elicitation", 11, {"sessionId": SESSION_A}),
            ("permission", 12, {"sessionId": SESSION_A}),
        ]

    @pytest.mark.parametrize("method", ["fs/read_text_file", "fs/write_text_file", "terminal/create", "x/unknown"])
    def test_unhandled_methods_return_false_for_method_not_found(self, adapter, method):
        """The ACP client then answers -32601 and OpenCode acts on its own."""
        _run_for(adapter, SESSION_A)

        assert adapter._on_request(3, 1, method, {"sessionId": SESSION_A}) is False

    def test_question_with_nobody_to_ask_is_declined(self, adapter):
        client = _RecordingClient()
        adapter._client = client  # type: ignore[assignment]

        async def _go():
            handled = adapter._on_request(3, 21, "elicitation/create", {"sessionId": "ses_gone"})
            await asyncio.sleep(0)
            return handled

        assert asyncio.run(_go()) is True
        assert client.responses == [(21, {"action": "decline"}, None)]

    def test_permission_with_nobody_to_ask_is_rejected_once(self, adapter):
        client = _RecordingClient()
        adapter._client = client  # type: ignore[assignment]
        params = {"sessionId": "ses_gone", "options": [
            {"optionId": "allow", "kind": "allow_once"},
            {"optionId": "no-thanks", "kind": "reject_once"},
        ]}

        async def _go():
            handled = adapter._on_request(2, 22, "session/request_permission", params)
            await asyncio.sleep(0)
            return handled

        assert asyncio.run(_go()) is True
        assert client.responses == [
            (22, {"outcome": {"outcome": "selected", "optionId": "no-thanks"}}, None),
        ]
