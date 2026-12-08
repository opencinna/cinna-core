"""Unit tests: ``DockerEnvironmentAdapter.start`` with a stale network.

A stopped container stores the id of its network. When the main compose
project is taken down and up again, the network returns under a new id and
plain ``up -d`` fails with "network <id> not found". ``start()`` then removes
the stale container (``container.remove()``, no ``force``) before a plain
``up -d`` that creates a fresh one, and only in that exact situation. A failed
removal never stops the start.

No Docker daemon: ``docker.from_env`` is stubbed, the container and network
lookups are fakes on ``adapter.docker_client``, and ``_run_compose_command``
and ``health_check`` are stubbed.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import docker.errors
import pytest

from app.services.environments.adapters.docker_adapter import (
    DockerEnvironmentAdapter,
)

UP = ["up", "-d"]
DEAD, LIVE, NAME = "dead-id", "live-id", "agent-bridge"
ABSENT = object()  # sentinel: the endpoint has no NetworkID key


def _container(status, network_id, remove_error=None):
    endpoint = {} if network_id is ABSENT else {"NetworkID": network_id}
    return SimpleNamespace(
        status=status,
        attrs={"NetworkSettings": {"Networks": {NAME: endpoint}}},
        remove=MagicMock(side_effect=remove_error),
    )


@pytest.fixture
def make_adapter(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "docker.from_env", lambda *args, **kwargs: MagicMock(), raising=True
    )

    def _make(container, existing=(), container_error=None, network_error=None):
        adapter = DockerEnvironmentAdapter(
            env_id=uuid.uuid4(), env_dir=tmp_path, port=8000, auth_token="t"
        )
        client = MagicMock()
        if container_error:
            client.containers.get.side_effect = container_error
        else:
            client.containers.get.return_value = container

        def get_network(id_or_name):
            if network_error:
                raise network_error
            if id_or_name in existing:
                return MagicMock()
            raise docker.errors.NotFound("no such network")

        client.networks.get.side_effect = get_network
        adapter.docker_client = client
        adapter._run_compose_command = AsyncMock()
        adapter.health_check = AsyncMock(
            return_value=SimpleNamespace(status="healthy", message="ok")
        )
        return adapter

    return _make


@pytest.mark.anyio
@pytest.mark.parametrize("status", ["exited", "created"])
async def test_stale_container_is_removed_before_a_plain_up(make_adapter, status):
    container = _container(status, DEAD)
    adapter = make_adapter(container, existing={NAME})
    calls = []
    container.remove.side_effect = lambda *a, **k: calls.append("remove")
    adapter._run_compose_command.side_effect = lambda args: calls.append(args)

    await adapter.start()

    container.remove.assert_called_once_with()  # no force=True
    assert calls == ["remove", UP]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "remove_error",
    [
        pytest.param(docker.errors.NotFound("gone"), id="not-found"),
        pytest.param(docker.errors.APIError("conflict"), id="api-error"),
    ],
)
async def test_failed_removal_still_runs_a_plain_up(make_adapter, remove_error):
    container = _container("exited", DEAD, remove_error=remove_error)
    adapter = make_adapter(container, existing={NAME})

    await adapter.start()

    container.remove.assert_called_once_with()
    adapter._run_compose_command.assert_awaited_once_with(UP)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "container, existing",
    [
        pytest.param(None, {NAME}, id="no-container"),
        pytest.param(_container("running", DEAD), {NAME}, id="running"),
        pytest.param(_container("restarting", DEAD), {NAME}, id="restarting"),
        pytest.param(_container("paused", DEAD), {NAME}, id="paused"),
        pytest.param(_container("exited", LIVE), {LIVE, NAME}, id="live-id"),
        pytest.param(_container("exited", ""), {NAME}, id="empty-id"),
        pytest.param(_container("exited", ABSENT), {NAME}, id="no-id-key"),
        pytest.param(_container("exited", DEAD), set(), id="id-and-name-missing"),
    ],
)
async def test_start_leaves_the_container_alone(make_adapter, container, existing):
    adapter = make_adapter(container, existing=existing)

    await adapter.start()

    if container is not None:
        container.remove.assert_not_called()
    adapter._run_compose_command.assert_awaited_once_with(UP)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"container_error": RuntimeError("daemon gone")}, id="container-get"),
        pytest.param({"network_error": RuntimeError("daemon gone")}, id="network-get"),
    ],
)
async def test_lookup_failure_never_blocks_a_plain_start(make_adapter, kwargs):
    container = _container("exited", DEAD)
    adapter = make_adapter(container, existing={NAME}, **kwargs)

    await adapter.start()

    container.remove.assert_not_called()
    adapter._run_compose_command.assert_awaited_once_with(UP)
