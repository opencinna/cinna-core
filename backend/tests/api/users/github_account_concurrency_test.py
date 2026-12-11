"""GitHub sign-in over real connections: refreshes and polls at once, and the pool.

The suite's one shared connection can't show a race between two workers or a
connection held over a call to GitHub, so these commit to the test database on
an engine of their own and delete their user again.
"""
import asyncio
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, event, text
from sqlmodel import Session

from app.api.deps import get_db
from app.core.config import settings
from app.main import app
from app.services.github.device_flow_service import GitHubDeviceFlowService
from app.services.github.token_service import GitHubTokenService
from tests.utils.fake_github import (
    Call,
    FakeGitHub,
    GitHubApi,
    age_coverage,
    expire_access,
    fake_github,
    github_json,
    github_rows,
    make_poll_due,
    sign_in,
    start_sign_in,
)
from tests.utils.fixtures import CREATE_SESSION_TARGETS_AGENT
from tests.utils.user import create_random_user_with_headers

WORKERS = 4


@pytest.fixture
def engine() -> Iterator[Engine]:
    engine = create_engine(str(settings.TEST_SQLALCHEMY_DATABASE_URI), pool_size=20)
    assert (engine.url.database or "").startswith("app_test")
    yield engine
    engine.dispose()


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGitHub]:
    with fake_github(monkeypatch) as fake:
        yield fake


@pytest.fixture
def api(
    engine: Engine, github: FakeGitHub, patch_create_session: None
) -> Iterator[GitHubApi]:
    """A committed user of the API, every session on ``engine``.

    After ``patch_create_session``, which it overrides.
    """

    def real_db() -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    with ExitStack() as stack:
        for target in CREATE_SESSION_TARGETS_AGENT:
            stack.enter_context(patch(target, lambda: Session(engine)))
        app.dependency_overrides[get_db] = real_db
        stack.callback(app.dependency_overrides.pop, get_db, None)
        client = stack.enter_context(TestClient(app))
        user, headers = create_random_user_with_headers(client)
        api = GitHubApi(client, headers, github)
        api.user_id = user["id"]  # type: ignore[attr-defined]
        try:
            yield api
        finally:
            r = client.delete(f"{settings.API_V1_STR}/users/me", headers=headers)
            assert r.status_code == 200, r.text
            with Session(engine) as session:
                assert github_rows(session, user["id"]) == (None, None)


@pytest.fixture
def user_id(api: GitHubApi) -> str:
    return api.user_id  # type: ignore[attr-defined,no-any-return]


def in_workers(engine: Engine, table: str, work: Callable[[], Any]) -> list[Any]:
    """``work()``'s results, from one thread and event loop per worker, at once.

    The rows of ``table`` stay locked until every worker waits for one, so all
    have got as far as claiming it when the first goes on.
    """

    async def run() -> Any:
        return await work()

    waiting = text(
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    with ThreadPoolExecutor(WORKERS) as pool, engine.connect() as lock:
        lock.execute(text(f"SELECT 1 FROM {table} FOR UPDATE"))
        started = [pool.submit(lambda: asyncio.run(run())) for _ in range(WORKERS)]
        try:
            deadline = time.monotonic() + 10
            with engine.connect() as look:
                while look.execute(waiting).scalar_one() < WORKERS:
                    assert time.monotonic() < deadline, "the workers never got there"
                    look.rollback()
                    time.sleep(0.02)
        finally:
            lock.rollback()
        return [future.result(30) for future in started]


async def wait_until(condition: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + 5
    while not condition() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    return condition()


@pytest.mark.parametrize("answers", ["rotated", "unreachable"])
def test_refreshes_at_once_make_one_call(
    api: GitHubApi, user_id: str, engine: Engine, github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch, answers: str,
) -> None:
    """All get the pair the one call brought; when it failed, none calls again."""
    with Session(engine) as db:
        sign_in(db, api)
        expire_access(db, user_id)
    losers: list[int] = []
    wait_for_it = GitHubTokenService._await_other_refresh

    async def counted(user: uuid.UUID) -> Any:
        losers.append(1)
        return await wait_for_it(user)

    monkeypatch.setattr(GitHubTokenService, "_await_other_refresh", counted)
    all_lost: list[bool] = []

    async def reply(_: Call) -> Any:
        all_lost.append(await wait_until(lambda: len(losers) == WORKERS - 1))
        if answers == "unreachable":
            return github_json({}, 503)
        return github_json(github.issue_tokens())

    github.reply("refresh", reply)

    async def work() -> Any:
        try:
            access = await GitHubTokenService.get_access(uuid.UUID(user_id))
        except Exception as exc:
            return getattr(exc, "code", exc)
        return access.token.get_secret_value() == github.access_token

    expected = True if answers == "rotated" else "github_unreachable"
    assert in_workers(engine, "github_account", work) == [expected] * WORKERS
    assert all_lost == [True]
    assert github.count("refresh") == 1
    assert api.status()["state"] == "connected"


def test_polls_at_once_make_one_call(
    api: GitHubApi, user_id: str, engine: Engine, github: FakeGitHub
) -> None:
    with Session(engine) as db:
        flow_id = start_sign_in(db, api)
    github.device_state = "approved"
    answered: list[str] = []
    all_lost: list[bool] = []

    async def reply(_: Call) -> Any:
        all_lost.append(await wait_until(lambda: len(answered) == WORKERS - 1))
        return github_json(github.issue_tokens())

    github.reply("poll", reply)

    async def work() -> str:
        state = await GitHubDeviceFlowService.poll(uuid.UUID(user_id), uuid.UUID(flow_id))
        answered.append(state)
        return state

    assert sorted(in_workers(engine, "github_device_flow", work)) == ["connected"] + ["pending"] * (WORKERS - 1)
    assert all_lost == [True]
    assert github.count("poll") == 1
    with Session(engine) as db:
        assert github_rows(db, user_id)[0].generation == 1


def test_no_connection_is_held_while_github_is_called(
    api: GitHubApi, user_id: str, engine: Engine, github: FakeGitHub
) -> None:
    checkouts: list[int] = []
    event.listen(engine, "checkout", lambda *_: checkouts.append(1))
    held: list[tuple[str, int]] = []
    github.observer = lambda call: held.append((call.endpoint, engine.pool.checkedout()))

    def settled() -> None:
        """An earlier request's own connection goes back after its answer."""
        deadline = time.monotonic() + 5
        while engine.pool.checkedout() and time.monotonic() < deadline:  # type: ignore[attr-defined]
            time.sleep(0.01)
        assert engine.pool.checkedout() == 0  # type: ignore[attr-defined]

    github.install("acme", repositories=["shop"])
    settled()
    flow_id = api.start().json()["flow_id"]
    with Session(engine) as db:
        make_poll_due(db, flow_id)
    github.device_state = "approved"
    settled()
    assert api.poll(flow_id).json() == {"state": "connected"}
    settled()
    assert api.status()["installations"]
    with Session(engine) as db:
        expire_access(db, user_id)
        age_coverage(db, user_id)
    settled()
    assert api.refresh().status_code == 200
    with Session(engine) as db:
        expire_access(db, user_id)
    settled()
    assert api.repositories().json()["data"]

    assert {endpoint for endpoint, _ in held} == {
        "device_code", "poll", "user", "installations", "repositories", "refresh",
    }
    assert [entry for entry in held if entry[1]] == []
    assert checkouts  # The requests did go through this engine.
