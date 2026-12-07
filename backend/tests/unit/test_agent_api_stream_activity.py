"""Unit tests: data flowing through an agent API stream counts as activity.

``AgentApiService.keep_alive_while_streaming`` bumps ``last_activity_at`` while
chunks flow, so a live event stream's environment is not suspended under it, and
aborts the stream of a caller who lost access.

The wiring into both proxy routes is covered by
``tests/api/agents/agent_api/agents_agent_api_test.py``
(``test_streamed_data_keeps_the_environment_alive``).
"""

import asyncio
import logging
import threading
import uuid
from collections.abc import AsyncGenerator
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.models import AgentEnvironment
from app.services.agent_api import agent_api_service
from app.services.agent_api.agent_api_service import (
    STREAM_ACTIVITY_INTERVAL_SECONDS as INTERVAL,
)
from app.services.agent_api.agent_api_service import (
    AgentApiService,
    AgentApiStreamRevokedError,
)
from app.services.environments.environment_suspension_scheduler import INACTIVITY_LIMITS

ENV_ID = uuid.uuid4()


class _Harness:
    """A fake clock, a fake DB session and an upstream whose chunk ``n`` arrives
    at ``arrivals[n]`` seconds."""

    def __init__(self) -> None:
        self.now = 0.0
        self.closed = False
        self.environment = MagicMock(spec=AgentEnvironment)
        self.session = MagicMock()
        self.session.__enter__.return_value = self.session
        self.session.get.return_value = self.environment
        self.still_allowed = MagicMock(return_value=True)

    @property
    def bumps(self) -> int:
        return self.session.commit.call_count

    async def upstream(self, arrivals: list[float]) -> AsyncGenerator[bytes]:
        try:
            for number, arrival in enumerate(arrivals):
                self.now = arrival
                yield b"%d" % number
        finally:
            self.closed = True

    def open(self, arrivals: list[float]) -> AsyncGenerator[bytes]:
        return AgentApiService.keep_alive_while_streaming(
            ENV_ID, self.upstream(arrivals), self.still_allowed
        )

    def drain(self, arrivals: list[float]) -> list[bytes]:
        """Read the whole stream, letting each bump finish before the next chunk."""

        async def run() -> list[bytes]:
            # One worker: a job queued now runs after every bump queued before it.
            loop = asyncio.get_running_loop()
            loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
            chunks = []
            async for chunk in self.open(arrivals):
                chunks.append(chunk)
                await loop.run_in_executor(None, lambda: None)
            return chunks

        return asyncio.run(run())


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> _Harness:
    fake = _Harness()
    monkeypatch.setattr(agent_api_service, "time", SimpleNamespace(monotonic=lambda: fake.now))
    monkeypatch.setattr(agent_api_service, "create_session", lambda: fake.session)
    return fake


def test_interval_is_well_below_the_shortest_suspension_threshold() -> None:
    """Two intervals can pass between bumps when a chunk lands just before one."""
    shortest = min(limit for limit in INACTIVITY_LIMITS.values() if limit is not None)
    assert 2 * INTERVAL < shortest.total_seconds() / 2


def test_response_shorter_than_the_interval_adds_no_write(harness: _Harness) -> None:
    assert harness.drain([0, 1, INTERVAL - 1]) == [b"0", b"1", b"2"]
    assert harness.bumps == 0
    harness.still_allowed.assert_not_called()
    assert harness.closed


def test_flowing_stream_bumps_once_per_interval(harness: _Harness) -> None:
    arrivals = [0, INTERVAL, INTERVAL + 1, 2 * INTERVAL - 1, 2 * INTERVAL, 2 * INTERVAL + 1]
    assert harness.drain(arrivals) == [b"0", b"1", b"2", b"3", b"4", b"5"]
    assert harness.bumps == 2
    harness.session.get.assert_called_with(AgentEnvironment, ENV_ID)
    harness.session.add.assert_called_with(harness.environment)
    # Each bump gives its session back.
    assert harness.session.__exit__.call_count == 2


def test_failing_bump_is_logged_and_retried_without_breaking_the_stream(
    harness: _Harness, caplog: pytest.LogCaptureFixture
) -> None:
    harness.session.commit.side_effect = RuntimeError("database is down")
    with caplog.at_level(logging.WARNING, logger=agent_api_service.__name__):
        assert harness.drain([0, INTERVAL, 2 * INTERVAL]) == [b"0", b"1", b"2"]
    assert harness.bumps == 2
    assert caplog.text.count("Could not recheck and bump") == 2


def test_refused_caller_is_not_bumped_for_and_the_stream_is_aborted(
    harness: _Harness, caplog: pytest.LogCaptureFixture
) -> None:
    harness.still_allowed.side_effect = [True, False]
    arrivals = [0, INTERVAL, 2 * INTERVAL, 2 * INTERVAL + 1, 2 * INTERVAL + 2]
    # Refused at chunk 2, so chunk 3 is the first one withheld: the stream is
    # aborted with an error, not ended as if it were complete.
    with caplog.at_level(logging.INFO, logger=agent_api_service.__name__):
        with pytest.raises(AgentApiStreamRevokedError):
            harness.drain(arrivals)
    assert caplog.text.count("ended because access was revoked") == 1
    assert harness.closed
    assert harness.now == 2 * INTERVAL + 1
    assert harness.bumps == 1
    harness.still_allowed.assert_called_with(harness.session)


def test_failing_recheck_does_not_end_the_stream(harness: _Harness) -> None:
    harness.still_allowed.side_effect = [RuntimeError("database is down"), True]
    assert harness.drain([0, INTERVAL, 2 * INTERVAL, 2 * INTERVAL + 1]) == [b"0", b"1", b"2", b"3"]
    assert harness.bumps == 1


def test_slow_bump_holds_back_no_chunk_and_is_not_piled_up(harness: _Harness) -> None:
    database = threading.Event()
    harness.session.commit.side_effect = lambda: database.wait(5)

    async def run() -> None:
        try:
            stream = harness.open([0, INTERVAL, 2 * INTERVAL, 3 * INTERVAL])
            assert [chunk async for chunk in stream] == [b"0", b"1", b"2", b"3"]
        finally:
            database.set()

    # asyncio.run waits for the worker threads, so every bump has been counted.
    asyncio.run(run())
    assert harness.bumps == 1


def test_closing_early_closes_the_upstream(harness: _Harness) -> None:
    async def run() -> None:
        stream = harness.open([0, 1])
        assert await anext(stream) == b"0"
        assert not harness.closed
        await stream.aclose()
        assert harness.closed

    asyncio.run(run())
