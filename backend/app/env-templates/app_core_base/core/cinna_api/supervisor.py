"""
Agent REST API supervisor (env-core, in-container).

Owns the lifecycle of the uvicorn child that serves the agent's REST API:

- **Lazy spawn-on-first-call:** the child is NOT started on env start. It is
  spawned only when a proxied request first reaches env-core, so a chat-only
  session pays zero API overhead (no child, no bound port).
- **Idle reap:** the child is stopped after ~5 minutes without API traffic — a
  within-container analogue of env suspension.
- **Health checks + restart:** mirrors the ``opencode serve`` supervision in
  ``opencode_sdk_adapter.py``.
- **Boot-error capture:** the child's stderr tail + the last import traceback
  are kept so ``_status`` can surface boot failures.
- **Import-only spec harvest:** the OpenAPI spec is harvested by running
  ``python -m core.cinna_api.harvest`` in a short-lived subprocess — it does
  NOT require the serving child to be up.

The child binds ``127.0.0.1:<internal_port>`` (localhost-only); it is reachable
only through env-core's proxy route.
"""
import asyncio
import hashlib
import json
import logging
import os
import sys
import time
from pathlib import Path

from core.agent_token import current_agent_token

logger = logging.getLogger(__name__)

# Internal port the child binds to (localhost-only). Distinct from env-core's
# own port and the OpenCode serve ports (4096/4097).
INTERNAL_PORT = int(os.getenv("AGENT_API_INTERNAL_PORT", "9100"))
INTERNAL_HOST = "127.0.0.1"
BASE_URL = f"http://{INTERNAL_HOST}:{INTERNAL_PORT}"

# How long to wait for the child to become healthy after spawning (seconds).
STARTUP_TIMEOUT = 20
# Stop the child after this much idle time without an API request (seconds).
IDLE_REAP_SECONDS = 300  # ~5 min
# How often the reaper checks for idleness (seconds).
REAP_CHECK_INTERVAL = 30
# A stop waits this long after SIGTERM, then kills uvicorn's reloader, which would
# orphan a worker that is still running (seconds).
STOP_TIMEOUT = 5
# So the worker must drop open streams sooner: without a limit uvicorn waits for
# them forever, on a stop and on a reload (seconds).
GRACEFUL_SHUTDOWN_TIMEOUT = 3
# Spec harvest subprocess timeout (seconds).
HARVEST_TIMEOUT = 30

AGENT_API_DIR = Path(os.getenv("AGENT_API_DIR", "/app/workspace/agent_api"))
SDK_PARENT_DIR = os.getenv("CINNA_API_SDK_PARENT", "/app/core")

# Optional isolated venv for agent-supplied dependencies (plan §3.4, §9).
# ZERO-INSTALL is the fast path: if there is no agent_api/requirements.txt, no
# venv is created and the child runs on the base image's interpreter. When a
# requirements.txt IS present, its deps are installed into a SEPARATE venv
# (agent_api/.venv) via ``uv`` so they cannot clobber env-core's own runtime.
REQUIREMENTS_FILE = AGENT_API_DIR / "requirements.txt"
# Declarative guardrails the backend reads alongside the spec (watched by the
# env-core reload watcher so a policy change is re-cached too).
POLICY_FILE = AGENT_API_DIR / "policy.yaml"
AGENT_API_VENV = AGENT_API_DIR / ".venv"
# Bound the install so a slow/huge requirements file can't hang a consumer's
# first call indefinitely.
VENV_INSTALL_TIMEOUT = 180  # seconds
# Marker storing the hash of the requirements.txt the venv was built from, so we
# only reinstall when the file actually changes.
_VENV_REQ_HASH_FILE = AGENT_API_VENV / ".cinna_req_sha256"

# Backend re-cache notification (after a reload / boot-error change).
_BACKEND_URL = os.getenv("BACKEND_URL", "http://host.docker.internal:8000")
_ENV_ID = os.getenv("ENV_ID", "")


def _import_httpx():
    try:
        import httpx
        return httpx
    except ImportError:
        return None


class VenvSetupError(RuntimeError):
    """``_ensure_venv`` could not create the venv or install requirements."""


class AgentApiSupervisor:
    """Supervises the lazily-spawned uvicorn child serving the agent REST API."""

    def __init__(self) -> None:
        self._process: asyncio.subprocess.Process | None = None
        self._start_lock = asyncio.Lock()
        # Serializes harvests (venv rebuild + import) so concurrent triggers
        # (reload watcher, Refresh, a completed capability request) never
        # rebuild the venv in parallel and always run against the latest tree.
        # Separate from ``_start_lock`` so a harvest never blocks a spawn.
        self._harvest_lock = asyncio.Lock()
        # Serializes ``_ensure_venv`` (hash check → rebuild → marker write):
        # a spawn (under ``_start_lock``) and a harvest (under
        # ``_harvest_lock``) may both need the venv at once and must never run
        # two ``uv venv`` on the same ``agent_api/.venv``.
        self._venv_lock = asyncio.Lock()
        self._last_activity: float = 0.0
        self._reaper_task: asyncio.Task | None = None
        self._boot_error: str | None = None
        self._stderr_tail: list[str] = []
        self._stderr_task: asyncio.Task | None = None

    # ------------------------------------------------------------------ #
    # Public API                                                          #
    # ------------------------------------------------------------------ #

    @property
    def child_running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    @property
    def boot_error(self) -> str | None:
        return self._boot_error

    def mark_activity(self) -> None:
        """Record API traffic (a request or a response chunk) so the idle reaper holds the child open."""
        self._last_activity = time.monotonic()

    async def ensure_running(self) -> bool:
        """
        Ensure the child is up and healthy, spawning it on first call.

        Returns True if the child is healthy and ready to receive proxied
        requests; False if it failed to become healthy within the budget (the
        caller should return 503 + Retry-After).
        """
        async with self._start_lock:
            if self.child_running and await self._is_healthy():
                self.mark_activity()
                return True
            # (Re)spawn.
            await self._spawn()
            ok = await self._wait_for_health()
            if ok:
                self.mark_activity()
                self._ensure_reaper()
            return ok

    async def get_status(self) -> dict:
        """Build/run status dict for the ``/agent-api/_status`` route.

        Live health is ground truth for the serving child: if the child is
        responding, the import succeeded, so a stale ``_boot_error`` captured
        from a *previous* crashed boot is cleared here. uvicorn ``--reload``
        restarts the app worker in-process without going through ``_spawn``, so
        without this a transient boot error would stick on screen even after the
        producer fixed the code and the child self-healed — the "poisoned API"
        symptom. The reported ``state`` therefore reflects the child's *current*
        health, not a historical failure.
        """
        from .discovery import has_agent_api

        has_app = has_agent_api()
        healthy = self.child_running and await self._is_healthy() if self.child_running else False
        if healthy and self._boot_error:
            # Child is serving again — the cached boot error is stale.
            self._boot_error = None
        if healthy:
            state = "running"
        elif self._boot_error:
            state = "error"
        elif has_app:
            state = "stopped"  # built but child not currently spawned (lazy)
        else:
            state = "empty"
        return {
            "state": state,
            "child_running": self.child_running,
            "has_app": has_app,
            "spec_available": has_app and self._boot_error is None,
            "internal_port": INTERNAL_PORT,
            "last_error": self._boot_error,
        }

    async def harvest_spec(self) -> dict:
        """
        Harvest the OpenAPI spec import-only (no serving child).

        Runs ``python -m core.cinna_api.harvest`` in a short-lived subprocess.
        On success returns the spec dict and clears any prior boot error. On
        failure records the boot error and raises RuntimeError with the captured
        traceback. Calls are serialized by ``_harvest_lock``.
        """
        async with self._harvest_lock:
            return await self._harvest_spec_locked()

    async def _harvest_spec_locked(self) -> dict:
        # Clear stale source bytecode so the fresh subprocess re-imports the
        # current source (defeats CPython's mtime-collision .pyc reuse) — this
        # is what lets `refresh` actually pick up a fix instead of re-importing
        # the broken bytecode.
        self._purge_source_pycache()

        env = {
            **os.environ,
            "CINNA_API_SDK_PARENT": SDK_PARENT_DIR,
            # Don't write .pyc for agent source — keep the tree free of bytecode
            # that a later fast edit could shadow.
            "PYTHONDONTWRITEBYTECODE": "1",
        }

        # Use the isolated venv's interpreter for the harvest too, so the
        # import-only harvest can import the agent's extra deps. Zero-install
        # falls back to env-core's own interpreter (``sys.executable``) — NOT a
        # bare ``python`` on PATH, which on this base image resolves to a
        # different interpreter that lacks fastapi/pydantic (env-core runs from
        # ``/app/.venv`` via ``fastapi run``). A venv-install failure here is
        # recorded as the boot error and surfaced to the owner.
        python_cmd = sys.executable
        # Only THIS call's install failure aborts the harvest: ``_ensure_venv``
        # raises it rather than going through the shared ``_boot_error``, so a
        # stale error from an earlier harvest or the child never blocks a fresh
        # harvest. Every exit path below records its own outcome.
        try:
            venv_python = await self._ensure_venv()
        except VenvSetupError as exc:
            self._boot_error = str(exc)
            raise RuntimeError(self._boot_error) from exc
        except Exception as exc:
            self._boot_error = f"agent_api venv setup failed: {exc}"
            raise RuntimeError(self._boot_error) from exc
        if venv_python is not None:
            python_cmd = str(venv_python)
            env["VIRTUAL_ENV"] = str(AGENT_API_VENV)
            env["PATH"] = f"{AGENT_API_VENV / 'bin'}:{env.get('PATH', '')}"

        try:
            proc = await asyncio.create_subprocess_exec(
                python_cmd, "-m", "core.cinna_api.harvest",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd="/app",
                env=env,
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=HARVEST_TIMEOUT
            )
        except asyncio.TimeoutError:
            self._boot_error = f"spec harvest timed out after {HARVEST_TIMEOUT}s"
            raise RuntimeError(self._boot_error)
        except Exception as exc:
            self._boot_error = f"spec harvest failed to launch: {exc}"
            raise RuntimeError(self._boot_error) from exc

        raw = stdout.decode("utf-8", errors="replace").strip()
        try:
            result = json.loads(raw)
        except json.JSONDecodeError:
            tail = stderr.decode("utf-8", errors="replace")[-2000:]
            self._boot_error = f"spec harvest produced no JSON. stderr: {tail}"
            raise RuntimeError(self._boot_error)

        if result.get("ok"):
            self._boot_error = None
            return result["spec"]

        self._boot_error = result.get("error") or "unknown harvest error"
        tb = result.get("traceback", "")
        raise RuntimeError(f"{self._boot_error}\n{tb}")

    async def shutdown(self) -> None:
        """Stop the child and cancel background tasks (called on env-core shutdown)."""
        await self._stop_child()
        if self._reaper_task is not None:
            self._reaper_task.cancel()

    # ------------------------------------------------------------------ #
    # Process management                                                  #
    # ------------------------------------------------------------------ #

    async def _spawn(self) -> None:
        """Launch the uvicorn child bound to localhost on the internal port."""
        await self._stop_child()  # idempotent — clean up a dead/zombie child
        self._boot_error = None
        self._stderr_tail = []

        # Clear stale source bytecode before the fresh child imports the API
        # (see _purge_source_pycache) so a just-fixed file is never shadowed by
        # bytecode compiled from the previous broken version.
        self._purge_source_pycache()

        env = {
            **os.environ,
            "CINNA_API_SDK_PARENT": SDK_PARENT_DIR,
            "PYTHONDONTWRITEBYTECODE": "1",
        }

        # Optional isolated venv: install agent_api/requirements.txt into
        # agent_api/.venv (zero-install fast path when absent). On install
        # failure we record the boot error and bail — the child is NOT spawned,
        # so a broken requirements file surfaces as an error state rather than a
        # crashing child.
        #
        # Zero-install default runs uvicorn via env-core's own interpreter
        # (``sys.executable``), NOT a bare ``uvicorn``/``python`` on PATH: on
        # this base image env-core runs from ``/app/.venv`` (via ``fastapi
        # run``) and a bare ``uvicorn`` is not on PATH while the default
        # ``python`` lacks fastapi — so a bare command crashes the child (502 →
        # consumer sees 503).
        uvicorn_cmd = [sys.executable, "-m", "uvicorn"]
        try:
            venv_python = await self._ensure_venv()
        except VenvSetupError as exc:
            # Install failure (already logged by _run_bounded).
            self._boot_error = str(exc)
            return
        except Exception as exc:  # defensive — never let venv setup crash env-core
            self._boot_error = f"agent_api venv setup failed: {exc}"
            logger.error(self._boot_error)
            return
        if venv_python is not None:
            # Run the child from the venv's interpreter so agent deps are
            # importable. The venv is built with --system-site-packages so
            # fastapi/uvicorn/httpx/pydantic from the base image stay available.
            venv_bin = str(AGENT_API_VENV / "bin")
            env["VIRTUAL_ENV"] = str(AGENT_API_VENV)
            env["PATH"] = f"{venv_bin}:{env.get('PATH', '')}"
            uvicorn_cmd = [str(AGENT_API_VENV / "bin" / "python"), "-m", "uvicorn"]

        logger.info("agent_api: spawning uvicorn child on %s", BASE_URL)
        self._process = await asyncio.create_subprocess_exec(
            *uvicorn_cmd, "core.cinna_api.serve:app",
            "--host", INTERNAL_HOST,
            "--port", str(INTERNAL_PORT),
            "--reload",
            "--reload-dir", str(AGENT_API_DIR),
            "--timeout-graceful-shutdown", str(GRACEFUL_SHUTDOWN_TIMEOUT),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            cwd="/app",
            env=env,
        )
        # Drain stderr into a bounded tail so boot errors are visible.
        self._stderr_task = asyncio.create_task(self._drain_stderr())

    async def _ensure_venv(self) -> Path | None:
        """
        Ensure the isolated agent-deps venv exists and is up to date.

        Returns the venv's python path when a venv is in use, or None for the
        zero-install fast path (no requirements.txt). On install failure raises
        ``VenvSetupError`` carrying the message; it never touches the shared
        ``self._boot_error`` (the caller records it), so a concurrent writer
        such as ``_drain_stderr`` cannot be mistaken for this call's failure.

        The venv is built with ``--system-site-packages`` so the base image's
        fastapi/uvicorn/httpx/pydantic remain importable; only the agent's extra
        deps are layered on top, in an isolated site so they cannot clobber
        env-core's own runtime.
        """
        if not REQUIREMENTS_FILE.is_file():
            # Zero-install fast path. If a stale venv exists from a previous
            # requirements.txt that was since deleted, leave it (harmless) but
            # don't use it.
            return None

        async with self._venv_lock:
            return await self._ensure_venv_locked()

    async def _ensure_venv_locked(self) -> Path | None:
        """Body of ``_ensure_venv``; caller holds ``_venv_lock``."""
        if not REQUIREMENTS_FILE.is_file():
            return None  # deleted while waiting for the lock

        req_text = REQUIREMENTS_FILE.read_bytes()
        req_hash = hashlib.sha256(req_text).hexdigest()

        venv_python = AGENT_API_VENV / "bin" / "python"
        # Reuse the venv if it exists and was built from the same requirements.
        if venv_python.is_file() and _VENV_REQ_HASH_FILE.is_file():
            try:
                if _VENV_REQ_HASH_FILE.read_text().strip() == req_hash:
                    return venv_python
            except OSError:
                pass  # fall through and rebuild

        # (Re)create the venv and install deps via uv, time-bounded.
        error = await self._run_bounded(
            ["uv", "venv", "--system-site-packages", str(AGENT_API_VENV)],
            "create venv",
        )
        if error:
            raise VenvSetupError(error)
        error = await self._run_bounded(
            [
                "uv", "pip", "install",
                "--python", str(venv_python),
                "-r", str(REQUIREMENTS_FILE),
            ],
            "install requirements",
        )
        if error:
            raise VenvSetupError(error)

        try:
            _VENV_REQ_HASH_FILE.write_text(req_hash)
        except OSError as exc:
            logger.warning("agent_api: could not write venv req-hash marker: %s", exc)
        logger.info("agent_api: isolated venv ready (%s)", AGENT_API_VENV)
        return venv_python

    async def _run_bounded(self, cmd: list[str], what: str) -> str | None:
        """Run a venv/install command with a hard timeout.

        Returns None on success, or the (logged) error message on failure.
        """
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(AGENT_API_DIR),
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=VENV_INSTALL_TIMEOUT
            )
        except asyncio.TimeoutError:
            error = (
                f"agent_api dependency {what} timed out after {VENV_INSTALL_TIMEOUT}s"
            )
            logger.error(error)
            return error
        except FileNotFoundError:
            error = "agent_api venv requires 'uv' which is not available"
            logger.error(error)
            return error
        except Exception as exc:
            error = f"agent_api dependency {what} failed to launch: {exc}"
            logger.error(error)
            return error

        if proc.returncode != 0:
            tail = stderr.decode("utf-8", errors="replace")[-2000:]
            error = f"agent_api dependency {what} failed:\n{tail}"
            logger.error(error)
            return error
        return None

    async def _drain_stderr(self) -> None:
        """Keep a bounded tail of the child's stderr for boot-error capture.

        Also self-heals the boot error: when uvicorn's ``--reload`` watcher
        restarts the app worker after the producer fixes a broken file, the
        child re-imports in-process (no ``_spawn``) and logs
        ``Application startup complete``. We clear the cached boot error on that
        signal so a transient import failure does not stick after a successful
        reload (the "poisoned API" symptom).
        """
        proc = self._process
        if proc is None or proc.stderr is None:
            return
        try:
            async for line_bytes in proc.stderr:
                line = line_bytes.decode("utf-8", errors="replace").rstrip()
                self._stderr_tail.append(line)
                if len(self._stderr_tail) > 100:
                    self._stderr_tail.pop(0)
                # A clean (re)start clears any prior boot error — the reload
                # succeeded, so the previous traceback is no longer current.
                if "Application startup complete" in line:
                    self._boot_error = None
                    continue
                # Heuristic: capture the most recent traceback-ish line.
                if "Error" in line or "Traceback" in line or "Exception" in line:
                    self._boot_error = "\n".join(self._stderr_tail[-20:])
        except Exception:
            pass

    def _purge_source_pycache(self) -> None:
        """Remove stale ``__pycache__`` under the agent_api source tree.

        Fast edit→sync→import cycles can defeat CPython's mtime-based ``.pyc``
        invalidation (1-second resolution): a corrected source file can be
        shadowed by bytecode compiled from the previous (broken) version, so a
        fresh harvest/spawn re-imports stale code. Clearing the source caches
        before each import guarantees the import sees the file on disk. The
        isolated dependency venv's caches are left intact (recompiling those on
        every harvest would be wasteful and they are never edited in place).
        Best-effort; never raises.
        """
        import shutil

        try:
            for pycache in AGENT_API_DIR.rglob("__pycache__"):
                if AGENT_API_VENV in pycache.parents:
                    continue  # leave the isolated deps venv's caches intact
                shutil.rmtree(pycache, ignore_errors=True)
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("agent_api: pycache purge skipped: %s", exc)

    async def _stop_child(self) -> None:
        """SIGTERM then SIGKILL the child. Idempotent."""
        proc = self._process
        self._process = None
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            self._stderr_task = None
        if proc is None or proc.returncode is not None:
            return
        try:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=STOP_TIMEOUT)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        except ProcessLookupError:
            pass
        except Exception as exc:
            logger.warning("agent_api: error stopping child: %s", exc)

    async def _wait_for_health(self) -> bool:
        """Poll the child's health until ready or STARTUP_TIMEOUT elapses."""
        deadline = time.monotonic() + STARTUP_TIMEOUT
        while time.monotonic() < deadline:
            # If the child died during boot, surface its error and stop.
            if self._process is not None and self._process.returncode is not None:
                if not self._boot_error:
                    self._boot_error = "\n".join(self._stderr_tail[-20:]) or "child exited during startup"
                logger.error("agent_api: child exited during startup: %s", self._boot_error)
                return False
            if await self._is_healthy():
                return True
            await asyncio.sleep(0.5)
        self._boot_error = self._boot_error or f"child did not become healthy within {STARTUP_TIMEOUT}s"
        return False

    async def _is_healthy(self) -> bool:
        """Return True if the child responds to a request on the internal port."""
        httpx = _import_httpx()
        if httpx is None:
            # Without httpx we can't check; assume alive if process is running.
            return self.child_running
        try:
            async with httpx.AsyncClient() as client:
                # /openapi.json always exists on a FastAPI app.
                resp = await client.get(f"{BASE_URL}/openapi.json", timeout=2.0)
                return resp.status_code < 500
        except Exception:
            return False

    # ------------------------------------------------------------------ #
    # Idle reaper                                                         #
    # ------------------------------------------------------------------ #

    def _ensure_reaper(self) -> None:
        if self._reaper_task is None or self._reaper_task.done():
            self._reaper_task = asyncio.create_task(self._reap_loop())

    async def _reap_loop(self) -> None:
        """Stop the child after IDLE_REAP_SECONDS without API traffic."""
        try:
            while True:
                await asyncio.sleep(REAP_CHECK_INTERVAL)
                if not self.child_running:
                    return  # nothing to reap; exit until next spawn re-arms us
                idle = time.monotonic() - self._last_activity
                if idle >= IDLE_REAP_SECONDS:
                    logger.info(
                        "agent_api: reaping idle child after %.0fs idle", idle
                    )
                    await self._stop_child()
                    return
        except asyncio.CancelledError:
            return

    # ------------------------------------------------------------------ #
    # Backend re-cache notification                                       #
    # ------------------------------------------------------------------ #

    async def notify_backend_reload(self) -> None:
        """
        Tell the backend to re-harvest + re-cache the spec after a reload.

        Best-effort; never raises. Uses the same BACKEND_URL + AGENT_AUTH_TOKEN
        + ENV_ID that the security-event proxy / file watcher use.
        """
        httpx = _import_httpx()
        auth_token = current_agent_token()  # per call: it rotates in a kept container
        if httpx is None or not auth_token or not _ENV_ID:
            return
        url = f"{_BACKEND_URL}/api/v1/environments/{_ENV_ID}/agent-api-reloaded"
        headers = {
            "Authorization": f"Bearer {auth_token}",
            "X-Agent-Env-Id": _ENV_ID,
        }
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.post(url, headers=headers)
        except Exception as exc:
            logger.debug("agent_api: backend reload notify failed (non-fatal): %s", exc)


# Module-level singleton — env-core routes import this.
agent_api_supervisor = AgentApiSupervisor()
