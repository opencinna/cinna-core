"""A cancel that lands while a finished relay session winds its tasks down.

No DB, no network. An AnyIO cancel scope swallows only a ``CancelledError``
that carries its own message, so the relay must pass the original one on.
Starlette's ``WebSocketTestSession`` cancels such a scope right after the
disconnect, which made the speech socket tests fail at random.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from unittest.mock import MagicMock, patch

import anyio

from app.services.voice_transcription import session as relay
from app.services.voice_transcription import tracker
from app.services.voice_transcription.config_service import ResolvedVoiceConfig
from tests.stubs.speech_adapter_stub import FakeSpeechAdapter
from tests.utils.voice_transcription import start_frame


class _Socket:
    """Sends ``start``, then disconnects; ``close`` times the scope's cancel."""

    def __init__(self, scope: anyio.CancelScope) -> None:
        self._scope = scope
        self._incoming = [
            {"type": "websocket.receive", "text": json.dumps(start_frame())},
            {"type": "websocket.disconnect"},
        ]

    async def accept(self) -> None: ...

    async def send_text(self, text: str) -> None: ...

    async def receive(self) -> dict[str, str]:
        await asyncio.sleep(0)  # one loop turn, so the session's other tasks start
        return self._incoming.pop(0)

    async def close(self, code: int) -> None:
        # Two loop turns on: the session has woken and cancelled its tasks, and
        # they have not run yet.
        loop = asyncio.get_running_loop()
        loop.call_soon(loop.call_soon, self._scope.cancel)


def test_cancel_during_wind_down_reaches_its_scope_and_teardown_runs_once() -> None:
    user_id = uuid.uuid4()
    tasks_at_record: list[int] = []
    config = MagicMock()
    config.resolve.return_value = ResolvedVoiceConfig(uuid.uuid4(), "google", None)
    usage = MagicMock()
    usage.record.side_effect = lambda *_: tasks_at_record.append(len(asyncio.all_tasks()))

    async def run() -> None:
        with anyio.CancelScope() as scope:
            await relay.VoiceSession(
                _Socket(scope), user_id=user_id, client_kind=None, recheck=lambda: True
            ).run()
        assert scope.cancelled_caught, "the cancel missed the wind-down"

    with (
        patch.object(relay.core_db, "create_session", MagicMock()),
        patch.object(relay, "VoiceTranscriptionConfigService", config),
        patch.object(relay, "VoiceTranscriptionUsageService", usage),
        patch.object(relay, "get_adapter", return_value=FakeSpeechAdapter()),
        patch.object(tracker, "release", wraps=tracker.release) as release,
    ):
        asyncio.run(run())

    # One ledger row, written with only the session's own task left running.
    assert tasks_at_record == [1]
    assert usage.record.call_args.args[1].outcome == "cancelled"
    assert release.call_count == 1
    assert tracker.live_count(user_id) == 0
