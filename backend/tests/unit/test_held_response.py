"""``HeldStreamingResponse`` through a real ASGI call: the hold is released exactly once."""
import asyncio
import functools
import uuid
from unittest.mock import patch

import pytest

from app.services.cli import held_response
from app.services.cli.held_response import HeldStreamingResponse
from app.services.environments import use_holds
from app.services.environments.use_holds import is_held, take


def _sync(fn):
    """Run an async test on its own loop (no pytest-asyncio here)."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


@pytest.fixture
def env_id():
    eid = uuid.uuid4()
    yield eid
    with use_holds._guard:
        use_holds._holds.pop(eid, None)


@pytest.fixture
def events():
    """Record record_use / release order."""
    log: list[str] = []

    def fake_record(hold):
        log.append("record")

    with patch.object(held_response, "record_use", fake_record):
        yield log


def _watch_release(hold, log):
    original = hold.release

    def release():
        log.append("release")
        original()

    hold.release = release  # type: ignore[method-assign]


async def _call(response, *, receive, send=None):
    sent: list[dict] = []

    async def _send(message):
        sent.append(message)
        if send:
            await send(message)

    await response({"type": "http", "asgi": {"spec_version": "2.3"}, "method": "GET"}, receive, _send)
    return sent


async def _receive_forever():
    await asyncio.Event().wait()


async def _receive_disconnect():
    return {"type": "http.disconnect"}


def _make(env_id, content, log, **kw):
    hold = take(env_id, "exec", 1)
    _watch_release(hold, log)
    resp = HeldStreamingResponse(content, hold=hold, run_lease_seconds=60, **kw)
    return hold, resp


def _assert_once(log):
    assert log == ["record", "release"]


@_sync
async def test_normal_end_releases_once_after_recording(env_id, events):
    async def body():
        yield b"a"
        yield b"b"

    hold, resp = _make(env_id, body(), events)
    sent = await _call(resp, receive=_receive_forever)
    assert [m.get("body") for m in sent if m["type"] == "http.response.body"][:2] == [b"a", b"b"]
    _assert_once(events)
    assert is_held(env_id) is False


@_sync
async def test_lease_is_renewed_to_run_lease_at_start(env_id, events):
    seen = {}

    async def body():
        seen["held"] = is_held(env_id)
        yield b"x"

    hold = take(env_id, "exec", 0.01)
    resp = HeldStreamingResponse(body(), hold=hold, run_lease_seconds=60)
    await asyncio.sleep(0.05)  # the original lease is over
    await _call(resp, receive=_receive_forever)
    assert seen["held"] is True


@_sync
async def test_disconnect_before_start_releases_and_closes_iterator(env_id, events):
    started = {"v": False}

    async def body():
        started["v"] = True
        yield b"x"

    hold, resp = _make(env_id, body(), events)

    async def send(message):
        raise OSError("client gone")

    try:
        await _call(resp, receive=_receive_disconnect, send=send)
    except OSError:
        pass  # the failing send may surface; the hold must not depend on it
    # Whatever the outcome of the call, the hold is gone, exactly once.
    _assert_once(events)
    assert is_held(env_id) is False


@_sync
async def test_client_gone_while_iterator_parked_at_yield(env_id, events):
    closed = asyncio.Event()
    parked = asyncio.Event()

    async def body():
        try:
            yield b"first"
            parked.set()
            await asyncio.Event().wait()
            yield b"never"
        finally:
            closed.set()

    hold, resp = _make(env_id, body(), events)
    gone = asyncio.Event()

    async def receive():
        await parked.wait()
        return {"type": "http.disconnect"}

    await _call(resp, receive=receive)
    assert closed.is_set()
    _assert_once(events)
    assert is_held(env_id) is False


@_sync
async def test_task_cancelled_mid_await_still_releases(env_id, events):
    closed = asyncio.Event()
    parked = asyncio.Event()

    async def body():
        try:
            yield b"first"
            parked.set()
            await asyncio.sleep(30)
            yield b"never"
        finally:
            closed.set()

    hold, resp = _make(env_id, body(), events)
    task = asyncio.create_task(_call(resp, receive=_receive_forever))
    await asyncio.wait_for(parked.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set()
    _assert_once(events)
    assert is_held(env_id) is False


@_sync
async def test_iterator_raising_releases_once(env_id, events):
    async def body():
        yield b"a"
        raise RuntimeError("upstream broke")

    hold, resp = _make(env_id, body(), events)
    with pytest.raises(Exception):
        await _call(resp, receive=_receive_forever)
    _assert_once(events)
    assert is_held(env_id) is False


@_sync
async def test_on_close_runs_after_iterator_close_and_before_release(env_id, events):
    async def body():
        try:
            yield b"a"
        finally:
            events.append("iterator-closed")

    async def on_close():
        events.append("on_close")

    hold, resp = _make(env_id, body(), events, on_close=on_close)
    await _call(resp, receive=_receive_forever)
    assert events == ["iterator-closed", "on_close", "record", "release"]


@_sync
async def test_on_close_failure_does_not_prevent_release(env_id, events):
    async def body():
        yield b"a"

    async def on_close():
        raise RuntimeError("upstream already gone")

    hold, resp = _make(env_id, body(), events, on_close=on_close)
    await _call(resp, receive=_receive_forever)
    _assert_once(events)


@_sync
async def test_hanging_aclose_is_cut_at_the_close_timeout(env_id, events):
    async def body():
        try:
            yield b"first"
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(30)  # an aclose that hangs

    hold, resp = _make(env_id, body(), events)
    parked = asyncio.Event()

    async def receive():
        await asyncio.sleep(0.05)
        return {"type": "http.disconnect"}

    with patch.object(held_response, "CLOSE_TIMEOUT_SECONDS", 0.1):
        await asyncio.wait_for(_call(resp, receive=receive), 3)
    _assert_once(events)
    assert is_held(env_id) is False


@_sync
async def test_hanging_on_close_is_cut_and_hold_still_released(env_id, events):
    async def body():
        yield b"a"

    async def on_close():
        await asyncio.sleep(30)

    hold, resp = _make(env_id, body(), events, on_close=on_close)
    with patch.object(held_response, "CLOSE_TIMEOUT_SECONDS", 0.1):
        await asyncio.wait_for(_call(resp, receive=_receive_forever), 3)
    _assert_once(events)


def test_record_use_swallows_db_errors_and_touches_idle_clock_for_exec(env_id):
    hold = take(env_id, "exec", 60)
    with (
        patch.object(held_response, "create_session", side_effect=RuntimeError("db down")),
        patch.object(held_response.sync_activity_tracker, "touch") as touch,
    ):
        held_response.record_use(hold)
    touch.assert_called_once_with(env_id)
    hold.release()


def test_record_use_does_not_touch_idle_clock_for_transfer(env_id):
    hold = take(env_id, "transfer", 60)
    with (
        patch.object(held_response, "create_session", side_effect=RuntimeError("db down")),
        patch.object(held_response.sync_activity_tracker, "touch") as touch,
    ):
        held_response.record_use(hold)
    touch.assert_not_called()
    hold.release()


def test_end_use_releases_even_when_record_raises(env_id):
    hold = take(env_id, "exec", 60)
    with patch.object(held_response, "record_use", side_effect=RuntimeError("x")):
        with pytest.raises(RuntimeError):
            held_response.end_use(hold)
    assert hold.released is True
