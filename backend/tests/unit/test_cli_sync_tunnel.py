"""
Unit tests for ``CLIService.run_sync_tunnel``: close codes and the idle close.

Fake client and env-core sockets, a fresh activity tracker, a scripted row. No
database, no HTTP. The idle timeout is shortened to a few hundred milliseconds
(``settings.CLI_SYNC_IDLE_TIMEOUT_SECONDS`` is read per connect).

Pairs with ``tests/api/cli/test_cli_live_sync.py`` (the same tunnel behind the
real route).
"""
import asyncio
import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from starlette.datastructures import Headers
from starlette.websockets import WebSocketDisconnect, WebSocketState

from app.core.config import settings
from app.services.cli import cli_service, held_response
from app.services.cli.cli_service import CLIService
from app.services.cli.sync_activity_tracker import SyncActivityTracker
from app.services.environments import use_holds
from app.services.sessions.message_service import MessageService

IDLE = 0.25  # idle timeout used by the tests, seconds


class FakeClient:
    """The client side: ``feed`` bytes in, read ``closed`` / ``sent`` out."""

    def __init__(self, headers: dict[str, str] | None = None):
        self.headers = Headers(headers or {})
        self.client_state = WebSocketState.CONNECTING
        self.accepted = False
        self.closed: tuple[int, str | None] | None = None
        self.sent: list = []
        self._inbox: asyncio.Queue = asyncio.Queue()

    async def accept(self):
        self.accepted = True
        self.client_state = WebSocketState.CONNECTED

    async def close(self, code=1000, reason=None):
        self.closed = (code, reason)
        self.client_state = WebSocketState.DISCONNECTED

    async def receive_bytes(self):
        item = await self._inbox.get()
        if item is None:
            raise WebSocketDisconnect(1001)
        return item

    async def send_bytes(self, data):
        self.sent.append(data)

    async def send_text(self, data):
        self.sent.append(data)

    def feed(self, data: bytes = b"x"):
        self._inbox.put_nowait(data)

    def disconnect(self):
        self._inbox.put_nowait(None)


class FakeEnvSocket:
    def __init__(self):
        self._inbox: asyncio.Queue = asyncio.Queue()
        self.sent: list = []
        self.closed = False
        self.on_close = None

    async def send(self, data):
        self.sent.append(data)

    async def recv(self):
        item = await self._inbox.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self):
        self.closed = True
        if self.on_close:
            self.on_close()

    def feed(self, data=b"y"):
        self._inbox.put_nowait(data)

    def drop(self):
        self._inbox.put_nowait(ConnectionError("env-core went away"))


class Rig:
    """Scripted row status plus fakes for everything the tunnel touches."""

    def __init__(self, statuses=("running",)):
        self.env_id = uuid.uuid4()
        self.agent = SimpleNamespace(id=uuid.uuid4())
        self.environment = SimpleNamespace(id=self.env_id, status="running")
        self.statuses = list(statuses)  # popped per read; the last one sticks
        self.reads = 0
        self.tracker = SyncActivityTracker()
        self.env_sockets: list[FakeEnvSocket] = []
        self.open_error: Exception | None = None
        self.ensure = AsyncMock()

    def read_environment(self, env_id):
        self.reads += 1
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if status is None:
            return None
        return SimpleNamespace(id=env_id, status=status, status_message=None)

    async def open_sync_websocket(self, url, headers):
        if self.open_error:
            raise self.open_error
        sock = FakeEnvSocket()
        self.env_sockets.append(sock)
        return sock

    def cli_ctx(self, environment="default"):
        return SimpleNamespace(
            agent=self.agent,
            environment=self.environment if environment == "default" else environment,
            cli_token=SimpleNamespace(id=uuid.uuid4()),
        )


@pytest.fixture
def rig(monkeypatch):
    r = Rig()
    monkeypatch.setattr(settings, "CLI_SYNC_IDLE_TIMEOUT_SECONDS", IDLE)
    monkeypatch.setattr(cli_service, "_ACTIVATION_POLL_SECONDS", 0.01)
    monkeypatch.setattr(cli_service, "ACTIVATION_WAIT_SECONDS", 0.1)
    monkeypatch.setattr(cli_service, "sync_activity_tracker", r.tracker)
    with (
        patch.object(r.tracker, "_update_env_sync_state"),
        patch.object(r.tracker, "_update_token_sync_ts"),
        patch.object(r.tracker, "_schedule_grace_period_suspend"),
        patch.object(CLIService, "_read_environment", staticmethod(r.read_environment)),
        patch.object(CLIService, "ensure_environment_running", r.ensure),
        patch.object(cli_service._aec_module.agent_env_connector, "open_sync_websocket", r.open_sync_websocket),
        patch.object(MessageService, "get_environment_url", return_value="http://env"),
        patch.object(MessageService, "get_auth_headers", return_value={}),
    ):
        yield r


PAUSE = {"x-cinna-sync-caps": "pause"}


def _tunnel(rig, client):
    return CLIService.run_sync_tunnel(client, rig.cli_ctx())


def _run(coro):
    return asyncio.run(asyncio.wait_for(coro, 5))


async def _until(predicate, limit=2.0):
    end = time.monotonic() + limit
    while not predicate():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.005)


# ------------------------------------------------------------------ idle close


class TestIdleClose:
    def test_idle_background_tunnel_closes_4408(self, rig):
        client = FakeClient(PAUSE)
        started = time.monotonic()
        _run(_tunnel(rig, client))
        assert client.closed == (4408, "idle")
        assert time.monotonic() - started >= IDLE - 0.05
        rig.ensure.assert_not_awaited()
        assert rig.env_sockets[0].closed is True
        assert rig.tracker.is_sync_warm(rig.env_id) is False

    def test_data_frame_restarts_the_clock_and_pings_do_not(self, rig):
        """Only frames the pumps receive count; a WebSocket ping never reaches them."""
        client = FakeClient(PAUSE)

        async def main():
            task = asyncio.create_task(_tunnel(rig, client))
            await _until(lambda: rig.env_sockets)
            await asyncio.sleep(IDLE * 0.6)
            client.feed()  # a data frame near the deadline
            fed_at = time.monotonic()
            await task
            return time.monotonic() - fed_at

        after_frame = _run(main())
        assert client.closed == (4408, "idle")
        assert after_frame >= IDLE - 0.05  # a full timeout after the frame

    def test_frame_from_env_core_counts_too(self, rig):
        client = FakeClient(PAUSE)

        async def main():
            task = asyncio.create_task(_tunnel(rig, client))
            await _until(lambda: rig.env_sockets)
            await asyncio.sleep(IDLE * 0.6)
            rig.env_sockets[0].feed()
            fed_at = time.monotonic()
            await task
            return time.monotonic() - fed_at

        assert _run(main()) >= IDLE - 0.05

    def test_frame_on_another_tunnel_keeps_this_one_open(self, rig):
        a, b = FakeClient(PAUSE), FakeClient(PAUSE)

        async def main():
            ta = asyncio.create_task(_tunnel(rig, a))
            tb = asyncio.create_task(_tunnel(rig, b))
            await _until(lambda: len(rig.env_sockets) == 2)
            started = time.monotonic()
            while time.monotonic() - started < IDLE * 2:
                b.feed()
                await asyncio.sleep(IDLE / 4)
            assert a.closed is None and b.closed is None  # past one timeout, A open
            await asyncio.gather(ta, tb)

        _run(main())
        assert a.closed == (4408, "idle") and b.closed == (4408, "idle")

    def test_running_exec_keeps_the_tunnel_open_and_its_end_restarts_the_clock(self, rig):
        client = FakeClient(PAUSE)

        async def main():
            hold = use_holds.take(rig.env_id, "exec", 60)
            task = asyncio.create_task(_tunnel(rig, client))
            await _until(lambda: rig.env_sockets)
            await asyncio.sleep(IDLE * 1.6)
            assert client.closed is None
            with (
                patch.object(held_response, "create_session"),
                patch.object(held_response, "sync_activity_tracker", rig.tracker),
            ):
                held_response.end_use(hold)
            ended = time.monotonic()
            await task
            return time.monotonic() - ended

        assert _run(main()) >= IDLE - 0.05
        assert client.closed == (4408, "idle")

    def test_timeout_zero_never_closes_idle(self, rig, monkeypatch):
        monkeypatch.setattr(settings, "CLI_SYNC_IDLE_TIMEOUT_SECONDS", 0)
        client = FakeClient(PAUSE)

        async def main():
            task = asyncio.create_task(_tunnel(rig, client))
            await _until(lambda: rig.env_sockets)
            await asyncio.sleep(IDLE * 1.5)
            assert client.closed is None
            client.disconnect()
            await task

        _run(main())
        assert client.closed == (1000, None)

    def test_foreground_mode_is_exempt_from_the_idle_close(self, rig):
        client = FakeClient({**PAUSE, "x-cinna-sync-mode": "Foreground"})

        async def main():
            task = asyncio.create_task(_tunnel(rig, client))
            await _until(lambda: rig.env_sockets)
            await asyncio.sleep(IDLE * 1.5)
            assert client.closed is None
            client.disconnect()
            await task

        _run(main())
        assert client.closed == (1000, None)

    def test_foreground_mode_is_not_exempt_from_suspended(self, rig):
        rig.statuses = ["running", "running", "suspended"]
        client = FakeClient({**PAUSE, "x-cinna-sync-mode": "foreground"})

        async def main():
            task = asyncio.create_task(_tunnel(rig, client))
            await _until(lambda: rig.env_sockets)
            rig.env_sockets[0].drop()  # the container stopped
            await task

        _run(main())
        assert client.closed == (4409, "suspended")

    def test_caps_header_is_comma_separated_and_case_insensitive(self, rig):
        client = FakeClient({"x-cinna-sync-caps": "Other, PAUSE"})
        _run(_tunnel(rig, client))
        assert client.closed == (4408, "idle")

    @pytest.mark.parametrize("intruder", ["frame", "exec"])
    def test_activity_during_teardown_gives_a_plain_close(self, rig, intruder):
        """The clock is checked again after teardown: a frame or exec that arrived
        meanwhile means the client should reconnect, not pause."""
        client = FakeClient(PAUSE)
        holds = []

        async def main():
            task = asyncio.create_task(_tunnel(rig, client))
            await _until(lambda: rig.env_sockets)

            def intrude():
                if intruder == "frame":
                    rig.tracker.touch(rig.env_id)
                else:
                    holds.append(use_holds.take(rig.env_id, "exec", 60))

            rig.env_sockets[0].on_close = intrude
            await task

        try:
            _run(main())
        finally:
            for hold in holds:
                hold.release()
        assert client.closed == (1000, None)


# ----------------------------------------------------------------- suspended


class TestSuspendedCodes:
    def test_suspended_at_connect(self, rig):
        rig.statuses = ["suspended"]
        client = FakeClient(PAUSE)
        _run(_tunnel(rig, client))
        assert client.accepted is True
        assert client.closed == (4409, "suspended")
        rig.ensure.assert_not_awaited()
        assert rig.env_sockets == []

    def test_turns_suspended_while_polling_activating(self, rig):
        rig.statuses = ["activating", "activating", "suspended"]
        client = FakeClient(PAUSE)
        _run(_tunnel(rig, client))
        assert client.closed == (4409, "suspended")
        rig.ensure.assert_not_awaited()

    def test_activation_that_outlasts_the_wait_is_unavailable(self, rig):
        rig.statuses = ["activating"]
        client = FakeClient(PAUSE)
        _run(_tunnel(rig, client))
        assert client.closed == (1013, None)
        rig.ensure.assert_not_awaited()

    def test_activating_then_running_goes_on(self, rig):
        rig.statuses = ["activating", "running"]
        client = FakeClient(PAUSE)

        async def main():
            task = asyncio.create_task(_tunnel(rig, client))
            await _until(lambda: rig.env_sockets)
            client.disconnect()
            await task

        _run(main())
        assert client.closed == (1000, None)

    @pytest.mark.parametrize("status", ["stopped", "error", "building"])
    def test_other_states_are_unavailable(self, rig, status):
        rig.statuses = [status]
        client = FakeClient(PAUSE)
        _run(_tunnel(rig, client))
        assert client.closed == (1013, None)
        rig.ensure.assert_not_awaited()

    def test_env_core_cannot_be_opened_and_row_is_suspended(self, rig):
        rig.statuses = ["running", "suspended"]  # settled read, then the re-read
        rig.open_error = RuntimeError("connection refused")
        client = FakeClient(PAUSE)
        _run(_tunnel(rig, client))
        assert client.closed == (4409, "suspended")
        rig.ensure.assert_not_awaited()
        assert rig.tracker.is_sync_warm(rig.env_id) is False

    def test_env_core_cannot_be_opened_and_row_is_running(self, rig):
        rig.open_error = RuntimeError("connection refused")
        client = FakeClient(PAUSE)
        _run(_tunnel(rig, client))
        assert client.closed == (1013, None)
        rig.ensure.assert_not_awaited()
        assert rig.tracker.is_sync_warm(rig.env_id) is False

    def test_connection_breaks_mid_session_on_a_suspended_row(self, rig):
        rig.statuses = ["running", "running", "suspended"]
        client = FakeClient(PAUSE)

        async def main():
            task = asyncio.create_task(_tunnel(rig, client))
            await _until(lambda: rig.env_sockets)
            rig.env_sockets[0].drop()
            await task

        _run(main())
        assert client.closed == (4409, "suspended")
        rig.ensure.assert_not_awaited()

    def test_connection_breaks_mid_session_while_a_wake_has_begun(self, rig):
        """Row is not ``suspended`` any more: a plain close; the reconnect waits."""
        rig.statuses = ["running", "running", "activating"]
        client = FakeClient(PAUSE)

        async def main():
            task = asyncio.create_task(_tunnel(rig, client))
            await _until(lambda: rig.env_sockets)
            rig.env_sockets[0].drop()
            await task

        _run(main())
        assert client.closed == (1000, None)

    def test_client_disconnect_is_a_plain_close(self, rig):
        client = FakeClient(PAUSE)

        async def main():
            task = asyncio.create_task(_tunnel(rig, client))
            await _until(lambda: rig.env_sockets)
            client.disconnect()
            await task

        _run(main())
        assert client.closed == (1000, None)

    def test_data_is_relayed_both_ways(self, rig):
        client = FakeClient(PAUSE)

        async def main():
            task = asyncio.create_task(_tunnel(rig, client))
            await _until(lambda: rig.env_sockets)
            client.feed(b"up")
            rig.env_sockets[0].feed(b"down")
            await _until(lambda: rig.env_sockets[0].sent and client.sent)
            client.disconnect()
            await task

        _run(main())
        assert rig.env_sockets[0].sent == [b"up"]
        assert client.sent == [b"down"]


class TestNoEnvironment:
    def test_pause_client_is_accepted_then_closed_1013(self, rig):
        client = FakeClient(PAUSE)
        _run(CLIService.run_sync_tunnel(client, rig.cli_ctx(environment=None)))
        assert client.accepted is True
        assert client.closed == (1013, None)
        rig.ensure.assert_not_awaited()

    def test_old_client_is_closed_1013_without_accept(self, rig):
        client = FakeClient()
        _run(CLIService.run_sync_tunnel(client, rig.cli_ctx(environment=None)))
        assert client.accepted is False
        assert client.closed == (1013, None)

    def test_environment_row_deleted_before_the_poll(self, rig):
        rig.statuses = [None]
        client = FakeClient(PAUSE)
        _run(_tunnel(rig, client))
        assert client.closed == (1013, None)


# ---------------------------------------------------------------- old clients


class TestOldClient:
    def test_old_client_wakes_and_is_accepted_after(self, rig):
        client = FakeClient()

        async def main():
            task = asyncio.create_task(_tunnel(rig, client))
            await _until(lambda: rig.env_sockets)
            assert client.accepted is True
            client.disconnect()
            await task

        _run(main())
        rig.ensure.assert_awaited_once_with(rig.environment, rig.agent)
        assert client.closed == (1000, None)

    def test_old_client_is_never_closed_idle_even_with_a_timeout(self, rig):
        client = FakeClient()

        async def main():
            task = asyncio.create_task(_tunnel(rig, client))
            await _until(lambda: rig.env_sockets)
            await asyncio.sleep(IDLE * 1.5)
            assert client.closed is None
            client.disconnect()
            await task

        _run(main())

    def test_old_client_never_gets_4409_on_a_suspended_row(self, rig):
        rig.statuses = ["running", "suspended"]
        client = FakeClient()

        async def main():
            task = asyncio.create_task(_tunnel(rig, client))
            await _until(lambda: rig.env_sockets)
            rig.env_sockets[0].drop()
            await task

        _run(main())
        assert client.closed == (1000, None)

    def test_old_client_when_the_wake_fails_gets_1013_before_accept(self, rig):
        rig.ensure.side_effect = RuntimeError("activation failed")
        client = FakeClient()
        _run(_tunnel(rig, client))
        assert client.accepted is False
        assert client.closed == (1013, None)
