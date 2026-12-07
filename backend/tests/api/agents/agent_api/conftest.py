import queue
import uuid
from collections.abc import Callable

import pytest
from sqlmodel import Session

StreamTick = tuple[uuid.UUID, Callable[[Session], bool]]


@pytest.fixture
def stream_ticks(monkeypatch: pytest.MonkeyPatch) -> "queue.Queue[StreamTick]":
    """Every proxied response ticks at once: ``(environment_id, still_allowed)``.

    The tick normally runs in a worker thread, where the test DB session must not
    go, so it only records; the test calls ``still_allowed(db)`` itself. What a
    tick does is unit-tested in tests/unit/test_agent_api_stream_activity.py.
    """
    ticks: queue.Queue[StreamTick] = queue.Queue()

    def record(environment_id: uuid.UUID, still_allowed: Callable[[Session], bool]) -> bool:
        ticks.put((environment_id, still_allowed))
        return True

    service = "app.services.agent_api.agent_api_service"
    monkeypatch.setattr(f"{service}.STREAM_ACTIVITY_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(f"{service}.AgentApiService._stream_tick", record)
    return ticks
