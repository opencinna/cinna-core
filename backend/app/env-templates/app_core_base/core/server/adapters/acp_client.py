"""
Minimal ACP client: JSON-RPC 2.0 over the stdio of an agent subprocess.

Used by the OpenCode adapter to drive ``opencode acp``. No dependency beyond
asyncio. One JSON message per line in both directions.

What it does:

- outbound requests with ids (:meth:`AcpClient.request`) and notifications
  (:meth:`AcpClient.notify`);
- inbound notifications go to ``on_notification(method, params)``;
- inbound requests go to ``on_request(request_id, method, params)``, which
  answers later via :meth:`AcpClient.respond` (a question stays open across
  backend turns). It returns ``False`` for a method it does not handle, and
  the client then answers ``-32601`` (that is also the answer to ``fs/*`` and
  ``terminal/*``: OpenCode writes the file itself on a -32601);
- messages are dispatched in the order they are read, so the replay that
  ``session/load`` streams before its response is fully delivered before the
  response resolves;
- spawn in a new session (own process group); stop = SIGTERM to the group,
  SIGKILL after a timeout, then reap what the engine left behind.

Process-tree note (OpenCode 2.2.5, probed): ``opencode acp`` runs one child,
``opencode serve --stdio``, in a process group of its OWN, so ``killpg`` on the
acp group does not reach it. SIGTERM to acp still takes the child down cleanly;
after a SIGKILL (or a crash) the child exits but is left a zombie under
whoever adopts it. This process makes itself a child subreaper (Linux) so the
orphan is adopted here, and :func:`reap_orphaned_engine_children` reaps exactly
those zombies (``opencode*`` processes this client did not spawn itself), never
anything an asyncio child watcher is waiting for.
"""

import asyncio
import ctypes
import itertools
import json
import logging
import os
import signal
from collections import deque
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# JSON-RPC error codes used here
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602

# A message larger than this kills the reader (a session/load replay of a long
# conversation is one notification per chunk, so this is generous).
STDOUT_LIMIT_BYTES = 64 * 1024 * 1024

STDERR_TAIL_LINES = 200

_PR_SET_CHILD_SUBREAPER = 36
_subreaper_set = False

NotificationHandler = Callable[[str, dict], None]
RequestHandler = Callable[[Any, str, dict], bool]


class AcpError(Exception):
    """A JSON-RPC error answer."""

    def __init__(self, code: Optional[int], message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class AcpProcessExited(Exception):
    """The agent process exited (or its stdout closed) before answering."""

    def __init__(self, returncode: Optional[int], stderr_tail: list[str]):
        tail = " | ".join(stderr_tail[-5:])
        super().__init__(f"agent process exited (rc={returncode}){': ' + tail if tail else ''}")
        self.returncode = returncode
        self.stderr_tail = stderr_tail


def make_child_subreaper() -> bool:
    """Adopt orphaned descendants (Linux ``PR_SET_CHILD_SUBREAPER``), once."""
    global _subreaper_set
    if _subreaper_set:
        return True
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
            return False
    except (OSError, AttributeError):
        return False
    _subreaper_set = True
    return True


def _read_proc_stat(pid: int) -> Optional[tuple[str, str, int]]:
    """``(comm, state, ppid)`` from ``/proc/<pid>/stat``, or ``None``."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    try:
        comm = raw[raw.index("(") + 1: raw.rindex(")")]
        rest = raw[raw.rindex(")") + 2:].split()
        return comm, rest[0], int(rest[1])
    except (ValueError, IndexError):
        return None


def reap_orphaned_engine_children(exclude: set[int] = frozenset()) -> int:
    """Reap zombie ``opencode*`` children of this process; returns how many.

    Only zombies (state ``Z``) named ``opencode*`` are touched, by pid, so the
    exit status of any process asyncio or ``subprocess`` is waiting for is never
    stolen. ``exclude`` holds the pids this module spawned itself (asyncio reaps
    those).
    """
    proc = Path("/proc")
    if not proc.is_dir():
        return 0
    me = os.getpid()
    reaped = 0
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid in exclude:
            continue
        stat = _read_proc_stat(pid)
        if not stat:
            continue
        comm, state, ppid = stat
        if ppid != me or state != "Z" or not comm.startswith("opencode"):
            continue
        try:
            if os.waitpid(pid, os.WNOHANG)[0] == pid:
                reaped += 1
        except ChildProcessError:
            pass
    if reaped:
        logger.info("Reaped %d orphaned engine process(es)", reaped)
    return reaped


# Strong references to pending _reap_soon tasks
_reap_tasks: set[asyncio.Future] = set()


async def _reap_soon(exclude_pid: int, attempts: int = 30, interval: float = 0.2) -> None:
    """Reap orphaned engine zombies for a few seconds after a process ended."""
    for _ in range(attempts):
        if reap_orphaned_engine_children(exclude={exclude_pid}):
            return
        await asyncio.sleep(interval)


class AcpClient:
    """One agent subprocess and its JSON-RPC connection."""

    def __init__(
        self,
        argv: list[str],
        *,
        env: dict[str, str],
        cwd: str,
        on_notification: NotificationHandler,
        on_request: RequestHandler,
        name: str = "acp",
    ):
        self._argv = argv
        self._env = env
        self._cwd = cwd
        self._on_notification = on_notification
        self._on_request = on_request
        self._name = name
        self._process: Optional[asyncio.subprocess.Process] = None
        self._pending: dict[int, asyncio.Future] = {}
        self._ids = itertools.count(1)
        self._write_lock = asyncio.Lock()
        self._reader_task: Optional[asyncio.Task] = None
        self._stderr_task: Optional[asyncio.Task] = None
        self._stderr: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
        self._closed = asyncio.Event()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    @property
    def pid(self) -> Optional[int]:
        return self._process.pid if self._process else None

    @property
    def returncode(self) -> Optional[int]:
        return self._process.returncode if self._process else None

    @property
    def alive(self) -> bool:
        return (
            self._process is not None
            and self._process.returncode is None
            and not self._closed.is_set()
        )

    def stderr_tail(self, count: int = 20) -> list[str]:
        return list(self._stderr)[-count:]

    async def start(self) -> None:
        make_child_subreaper()
        self._process = await asyncio.create_subprocess_exec(
            *self._argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._env,
            cwd=self._cwd,
            start_new_session=True,
            limit=STDOUT_LIMIT_BYTES,
        )
        logger.info("%s started (pid=%d)", self._name, self._process.pid)
        self._reader_task = asyncio.create_task(self._read_stdout())
        self._stderr_task = asyncio.create_task(self._read_stderr())

    async def wait_closed(self) -> None:
        await self._closed.wait()

    async def stop(self, timeout: float) -> None:
        """SIGTERM the process group, SIGKILL after ``timeout``, reap leftovers."""
        process = self._process
        if process is None:
            return
        if process.returncode is None:
            self._signal_group(signal.SIGTERM)
            try:
                await asyncio.wait_for(process.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                logger.warning("%s did not exit in %ss, killing it", self._name, timeout)
                self._signal_group(signal.SIGKILL)
                try:
                    await asyncio.wait_for(process.wait(), timeout=timeout)
                except asyncio.TimeoutError:
                    logger.error("%s survived SIGKILL (pid=%d)", self._name, process.pid)
        await self._finish_reader()
        # Give an orphaned `serve --stdio` a moment to exit, then reap it.
        for _ in range(10):
            if reap_orphaned_engine_children(exclude={process.pid}):
                break
            await asyncio.sleep(0.1)

    def _signal_group(self, sig: signal.Signals) -> None:
        pid = self.pid
        if pid is None:
            return
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass

    async def _finish_reader(self) -> None:
        for task in (self._reader_task, self._stderr_task):
            if task is None or task.done():
                continue
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=2)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                task.cancel()
            except Exception:  # noqa: BLE001 — teardown only
                pass

    # ------------------------------------------------------------------
    # Outbound
    # ------------------------------------------------------------------

    async def _send(self, message: dict) -> None:
        if not self.alive or self._process.stdin is None:
            raise AcpProcessExited(self.returncode, self.stderr_tail())
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            try:
                self._process.stdin.write(data)
                await self._process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError) as exc:
                raise AcpProcessExited(self.returncode, self.stderr_tail()) from exc

    async def request(self, method: str, params: dict, timeout: Optional[float] = None) -> Any:
        """Send a request; return its ``result`` or raise :class:`AcpError`."""
        future = self.start_request(method, params)
        request_id = self._request_id_of(future)
        try:
            if timeout is None:
                return await future
            return await asyncio.wait_for(asyncio.shield(future), timeout=timeout)
        except asyncio.TimeoutError:
            self._pending.pop(request_id, None)
            raise

    def start_request(self, method: str, params: dict) -> asyncio.Future:
        """Send a request without waiting; the future resolves to the result.

        The future raises :class:`AcpError` / :class:`AcpProcessExited`.
        """
        request_id = next(self._ids)
        future = asyncio.get_running_loop().create_future()
        future.acp_request_id = request_id  # type: ignore[attr-defined]
        self._pending[request_id] = future
        message = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}

        async def _write() -> None:
            try:
                await self._send(message)
            except AcpProcessExited as exc:
                self._pending.pop(request_id, None)
                if not future.done():
                    future.set_exception(exc)

        task = asyncio.ensure_future(_write())
        future.acp_write_task = task  # type: ignore[attr-defined]  # keep a reference
        return future

    @staticmethod
    def _request_id_of(future: asyncio.Future) -> Optional[int]:
        return getattr(future, "acp_request_id", None)

    async def notify(self, method: str, params: dict) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})

    async def respond(self, request_id: Any, result: Any = None, error: Optional[dict] = None) -> None:
        message: dict = {"jsonrpc": "2.0", "id": request_id}
        if error is not None:
            message["error"] = error
        else:
            message["result"] = result if result is not None else {}
        await self._send(message)

    # ------------------------------------------------------------------
    # Inbound
    # ------------------------------------------------------------------

    async def _read_stdout(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        stdout = self._process.stdout
        try:
            while True:
                try:
                    line = await stdout.readline()
                except ValueError:
                    logger.error("%s: oversized message on stdout, closing", self._name)
                    break
                if not line:
                    break
                try:
                    message = json.loads(line)
                except ValueError:
                    logger.debug("%s: non-JSON stdout line: %s", self._name, line[:200])
                    continue
                if isinstance(message, dict):
                    await self._dispatch(message)
        finally:
            self._closed.set()
            try:
                await asyncio.wait_for(self._process.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass
            exited = AcpProcessExited(self._process.returncode, self.stderr_tail())
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(exited)
            self._pending.clear()
            # After a SIGKILL or a crash, `serve --stdio` outlives acp briefly
            # and is adopted here (subreaper); reap it once it has exited.
            task = asyncio.ensure_future(_reap_soon(self._process.pid))
            _reap_tasks.add(task)
            task.add_done_callback(_reap_tasks.discard)

    async def _read_stderr(self) -> None:
        assert self._process is not None and self._process.stderr is not None
        try:
            async for raw in self._process.stderr:
                self._stderr.append(raw.decode("utf-8", errors="replace").rstrip())
        except (ValueError, asyncio.LimitOverrunError):
            pass

    async def _dispatch(self, message: dict) -> None:
        method = message.get("method")
        if method is None:
            future = self._pending.pop(message.get("id"), None)
            if future is None or future.done():
                return
            if "error" in message and message["error"] is not None:
                err = message["error"] if isinstance(message["error"], dict) else {}
                future.set_exception(
                    AcpError(err.get("code"), str(err.get("message") or "error"), err.get("data"))
                )
            else:
                future.set_result(message.get("result"))
            return

        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if "id" in message:
            handled = False
            try:
                handled = self._on_request(message["id"], method, params)
            except Exception:  # noqa: BLE001 — a handler bug must not kill the reader
                logger.exception("%s: request handler failed for %s", self._name, method)
            if not handled:
                try:
                    await self.respond(
                        message["id"],
                        error={"code": METHOD_NOT_FOUND, "message": f"Method not supported: {method}"},
                    )
                except AcpProcessExited:
                    pass
            return

        try:
            self._on_notification(method, params)
        except Exception:  # noqa: BLE001
            logger.exception("%s: notification handler failed for %s", self._name, method)
