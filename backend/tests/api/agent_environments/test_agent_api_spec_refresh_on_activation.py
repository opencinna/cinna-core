"""Agent REST API spec re-harvest when an environment reaches ``running``.

``AgentApiService.handle_environment_activated`` is registered for
ENVIRONMENT_ACTIVATED (emitted by env start / activate / rebuild). For an
``agent_api_enabled`` agent it calls ``refresh_spec_cache(<env id>)`` so edits
synced while the env was down do not leave a stale cached spec. It is
best-effort and must never affect the environment status.

The real transition is driven: create the agent, toggle ``agent_api_enabled``
through the API, then ``drain_tasks()`` runs the env build -> running ->
ENVIRONMENT_ACTIVATED -> handler chain.
"""
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from tests.utils.agent import create_agent_via_api, update_agent
from tests.utils.background_tasks import drain_tasks
from tests.utils.environment import list_environments
from tests.utils.fixtures import patched_create_sessions

REFRESH = "app.services.agent_api.agent_api_service.AgentApiService.refresh_spec_cache"


@pytest.fixture(autouse=True)
def patch_agent_api_service_session(db):
    """The handler opens its own session; route it to the test transaction."""
    with patched_create_sessions(
        db, ["app.services.agent_api.agent_api_service.create_session"]
    ):
        yield


class _Spy:
    def __init__(self):
        self.calls: list = []

    def factory(self, env_id):
        self.calls.append(str(env_id))
        return self._noop()

    @staticmethod
    async def _noop():
        return None


def _build_env(client, headers, *, agent_api_enabled: bool):
    agent = create_agent_via_api(client, headers)
    if agent_api_enabled:
        update_agent(client, headers, agent["id"], agent_api_enabled=True)
    return agent


def test_env_reaching_running_refreshes_spec_for_agent_api_enabled_agent(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    h = superuser_token_headers
    spy = _Spy()
    with patch(REFRESH, new_callable=MagicMock, side_effect=spy.factory):
        agent = _build_env(client, h, agent_api_enabled=True)
        drain_tasks()

    envs = list_environments(client, h, agent["id"])["data"]
    assert len(envs) == 1
    assert envs[0]["status"] == "running"
    assert spy.calls == [envs[0]["id"]]


def test_env_reaching_running_does_not_refresh_spec_for_non_enabled_agent(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    h = superuser_token_headers
    spy = _Spy()
    with patch(REFRESH, new_callable=MagicMock, side_effect=spy.factory):
        agent = _build_env(client, h, agent_api_enabled=False)
        drain_tasks()

    envs = list_environments(client, h, agent["id"])["data"]
    assert envs[0]["status"] == "running"
    assert spy.calls == []


def test_raising_spec_refresh_does_not_affect_environment_status(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    h = superuser_token_headers

    async def boom(_env_id):
        raise RuntimeError("env-core unreachable")

    with patch(REFRESH, new=boom):
        agent = _build_env(client, h, agent_api_enabled=True)
        try:
            drain_tasks()
        except RuntimeError as exc:  # collector re-raises a detached handler failure
            assert "env-core unreachable" in str(exc)

    env = list_environments(client, h, agent["id"])["data"][0]
    assert env["status"] == "running"
    assert env["is_active"] is True
