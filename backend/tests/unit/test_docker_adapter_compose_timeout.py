"""Unit tests: ``DockerEnvironmentAdapter._run_compose_command`` timeout and cancellation.

The compose process is stopped (SIGTERM, then SIGKILL after a grace period) and
reaped when it does not finish in time and when the caller is cancelled.

No Docker: ``docker.from_env`` is stubbed and ``asyncio.create_subprocess_exec``
launches a harmless real ``sleep`` (or a shell that ignores SIGTERM) instead of
docker-compose. The timeouts are patched to fractions of a second.
"""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import MagicMock

import pytest

from app.services.environments.adapters import docker_adapter
from app.services.environments.adapters.docker_adapter import DockerEnvironmentAdapter

WAIT = 15
_real_exec = asyncio.create_subprocess_exec


@pytest.fixture
def adapter(monkeypatch, tmp_path):
    monkeypatch.setattr("docker.from_env", lambda *a, **k: MagicMock(), raising=True)
    monkeypatch.setattr(docker_adapter, "COMPOSE_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(docker_adapter, "COMPOSE_TERMINATE_GRACE_SECONDS", 0.3)
    return DockerEnvironmentAdapter(
        env_id=uuid.uuid4(), env_dir=tmp_path, port=8000, auth_token="t"
    )


@pytest.fixture
def launched(monkeypatch):
    """Replace the compose launch; ``argv`` is the stand-in command, ``procs`` what ran."""
    state = {"argv": ["sleep", "30"], "procs": []}

    async def fake_exec(*_cmd, **kwargs):
        proc = await _real_exec(*state["argv"], **kwargs)
        state["procs"].append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    yield state
    for proc in state["procs"]:
        if proc.returncode is None:
            proc.kill()


def test_timeout_raises_runtime_error_and_reaps_process(adapter, launched):
    async def main():
        with pytest.raises(RuntimeError, match="Rebuild"):
            await asyncio.wait_for(adapter._run_compose_command(["up", "-d"]), WAIT)

    asyncio.run(main())
    (proc,) = launched["procs"]
    assert proc.returncode is not None  # reaped, not left running


def test_cancellation_reaps_process_and_propagates(adapter, launched):
    async def main():
        task = asyncio.create_task(adapter._run_compose_command(["up", "-d"]))
        while not launched["procs"]:  # wait for the launch, bounded by the outer wait_for
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT)

    asyncio.run(asyncio.wait_for(main(), WAIT))
    (proc,) = launched["procs"]
    assert proc.returncode is not None


def test_process_ignoring_sigterm_is_killed(adapter, launched):
    # The ignored SIGTERM survives ``exec``, so only SIGKILL stops the sleep.
    # ``exec`` leaves no child holding the pipes open after the kill.
    launched["argv"] = ["sh", "-c", "trap '' TERM; exec sleep 30"]

    async def main():
        with pytest.raises(RuntimeError, match="Rebuild"):
            await asyncio.wait_for(adapter._run_compose_command(["up", "-d"]), WAIT)

    asyncio.run(main())
    (proc,) = launched["procs"]
    assert proc.returncode == -9  # SIGKILL
