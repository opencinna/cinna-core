"""Unit tests: ``TemplateImageService._build_image`` timeout and cancellation.

The ``docker build`` process is stopped and reaped when it does not finish in
time and when the caller is cancelled, and the template lock is released.

No Docker: the image lookup is stubbed and ``asyncio.create_subprocess_exec``
launches a harmless real ``sleep`` instead of docker build. The SIGKILL
escalation is covered in ``test_docker_adapter_compose_timeout.py``.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import docker.errors
import pytest

from app.services.environments import template_image_service as module
from app.services.environments.template_image_service import TemplateImageService

WAIT = 15
_real_exec = asyncio.create_subprocess_exec


@pytest.fixture
def service(monkeypatch, tmp_path):
    (tmp_path / "tpl").mkdir()
    client = MagicMock()
    client.images.get.side_effect = docker.errors.ImageNotFound("not found")
    svc = TemplateImageService(tmp_path)
    monkeypatch.setattr(svc, "_get_docker_client", lambda: client)
    return svc


@pytest.fixture
def procs(monkeypatch):
    launched = []

    async def fake_exec(*_cmd, **kwargs):
        proc = await _real_exec("sleep", "30", **kwargs)
        launched.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    yield launched
    for proc in launched:
        if proc.returncode is None:
            proc.kill()


def test_timeout_raises_runtime_error_and_reaps_process(service, procs, monkeypatch):
    monkeypatch.setattr(module, "BUILD_TIMEOUT_SECONDS", 0.3)

    async def main():
        with pytest.raises(RuntimeError, match="did not finish within"):
            await asyncio.wait_for(service.ensure_template_image("tpl"), WAIT)

    asyncio.run(main())
    (proc,) = procs
    assert proc.returncode is not None  # reaped, not left running
    assert not service.is_build_in_flight("tpl")


def test_cancellation_reaps_process_and_propagates(service, procs):
    async def main():
        task = asyncio.create_task(service.ensure_template_image("tpl"))
        while not procs:  # wait for the launch, bounded by the outer wait_for
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT)

    asyncio.run(asyncio.wait_for(main(), WAIT))
    (proc,) = procs
    assert proc.returncode is not None
    assert not service.is_build_in_flight("tpl")
