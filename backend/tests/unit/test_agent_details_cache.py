"""Unit tests for AgentDetailsCacheService — no HTTP, no database.

Pattern: ``tests/unit/test_cli_commands_service.py``. The adapter is a fake
serving ``WorkspaceItemMeta`` + a byte stream per path; the DB session is a
fake whose ``get`` returns one in-memory env row, so ``_persist`` writes the
cache columns onto it.

Covers:
  1. fetch persists the resolved winner (raw, not normalised) and warnings
  2. meta.size over the cap → ``too_large`` with no read of the stream
  3. both files missing clears format and content
  4. an adapter error records ``agent_details_error`` and keeps the copy
  5. a folder (zip) at a reserved path counts as absent
  6. handle_post_action_event: ``changed_files`` naming either path forces
     past the 30 s rate limit; other events respect it

End to end (activation, watcher callback, stopped env) is covered in
``tests/api/agents/core/agents_details_test.py``.
"""
import asyncio
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.models.events.event import EventType
from app.services.agents.agent_details import cache as _mod
from app.services.agents.agent_details.cache import AgentDetailsCacheService
from app.services.agents.agent_details.custom_file import (
    DETAILS_HTML_PATH,
    DETAILS_MD_PATH,
    MAX_DETAILS_BYTES,
)
from app.services.environments.adapters.base import WorkspaceItemMeta


class _Stream:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.read = False

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        self.read = True
        yield self.data


class _FakeAdapter:
    def __init__(self, files: dict[str, bytes], *, sizes=None, types=None, error=None):
        self.files = files
        self.sizes = sizes or {}
        self.types = types or {}
        self.error = error
        self.streams: dict[str, _Stream] = {}

    async def fetch_workspace_item_with_meta(self, path: str):
        if self.error is not None:
            raise self.error
        stream = _Stream(self.files.get(path, b""))
        self.streams[path] = stream
        if path not in self.files:
            return WorkspaceItemMeta(exists=False), stream
        return (
            WorkspaceItemMeta(
                exists=True,
                size=self.sizes.get(path, len(self.files[path])),
                content_type=self.types.get(path, "application/octet-stream"),
            ),
            stream,
        )


class _FakeSession:
    def __init__(self, env) -> None:
        self.env = env
        self.commits = 0

    def get(self, _model, env_id):
        return self.env if env_id == self.env.id else None

    def add(self, _obj) -> None:
        pass

    def commit(self) -> None:
        self.commits += 1


def _env(**columns):
    base = dict(
        id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        agent_details_format=None,
        agent_details_content=None,
        agent_details_warnings=None,
        agent_details_fetched_at=None,
        agent_details_error=None,
    )
    base.update(columns)
    return SimpleNamespace(**base)


@contextmanager
def _adapter(adapter: _FakeAdapter):
    lm = SimpleNamespace(get_adapter=lambda env: adapter)
    with patch(
        "app.services.environments.environment_service.EnvironmentService.get_lifecycle_manager",
        return_value=lm,
    ):
        yield


@pytest.fixture(autouse=True)
def _clear_rate_limit():
    _mod._rate_limit_lock.clear()
    yield
    _mod._rate_limit_lock.clear()


def _fetch(env, adapter):
    session = _FakeSession(env)
    with _adapter(adapter):
        result = asyncio.run(AgentDetailsCacheService.fetch(env, db_session=session))
    return result, session


# ── fetch ────────────────────────────────────────────────────────────────


def test_fetch_persists_the_raw_winner_and_warnings() -> None:
    html = b"<html><body>Raw page</body></html>"
    env = _env()
    result, session = _fetch(
        env, _FakeAdapter({DETAILS_HTML_PATH: html, DETAILS_MD_PATH: b"# md"})
    )
    assert result.format == "html"
    assert env.agent_details_format == "html"
    # Stored raw: the CSP normalisation runs at serve time.
    assert env.agent_details_content == html.decode()
    assert env.agent_details_warnings == ["both_present"]
    assert isinstance(env.agent_details_fetched_at, datetime)
    assert env.agent_details_error is None
    assert session.commits == 1
    assert AgentDetailsCacheService.is_rate_limited(env.id)


def test_size_over_cap_is_too_large_without_reading_the_stream() -> None:
    env = _env()
    adapter = _FakeAdapter(
        {DETAILS_HTML_PATH: b"small", DETAILS_MD_PATH: b"# fine"},
        sizes={DETAILS_HTML_PATH: MAX_DETAILS_BYTES + 1},
    )
    _fetch(env, adapter)
    assert adapter.streams[DETAILS_HTML_PATH].read is False
    assert adapter.streams[DETAILS_MD_PATH].read is True
    assert env.agent_details_format == "markdown"
    assert env.agent_details_content == "# fine"
    assert env.agent_details_warnings == ["both_present", "too_large"]


def test_unknown_size_is_bounded_by_the_read() -> None:
    env = _env()
    adapter = _FakeAdapter(
        {DETAILS_MD_PATH: b"a" * (MAX_DETAILS_BYTES + 5)},
        sizes={DETAILS_MD_PATH: None},
    )
    _fetch(env, adapter)
    assert env.agent_details_format is None
    assert env.agent_details_warnings == ["too_large"]


def test_both_missing_clears_the_cache() -> None:
    env = _env(
        agent_details_format="markdown",
        agent_details_content="# old",
        agent_details_warnings=["both_present"],
    )
    _fetch(env, _FakeAdapter({}))
    assert env.agent_details_format is None
    assert env.agent_details_content is None
    assert env.agent_details_warnings == []
    assert env.agent_details_fetched_at is not None


def test_a_folder_at_the_reserved_path_counts_as_absent() -> None:
    env = _env()
    _fetch(
        env,
        _FakeAdapter(
            {DETAILS_HTML_PATH: b"PK\x03\x04zip"},
            types={DETAILS_HTML_PATH: "application/zip"},
        ),
    )
    assert env.agent_details_format is None
    assert env.agent_details_warnings == []


def test_adapter_error_keeps_the_previous_copy() -> None:
    env = _env(
        agent_details_format="markdown",
        agent_details_content="# previous",
        agent_details_warnings=[],
    )
    result, session = _fetch(env, _FakeAdapter({}, error=RuntimeError("down")))
    assert result is None
    assert env.agent_details_format == "markdown"
    assert env.agent_details_content == "# previous"
    assert env.agent_details_error == "adapter_error"
    assert session.commits == 1
    assert not AgentDetailsCacheService.is_rate_limited(env.id), (
        "a failed fetch does not start the rate-limit window"
    )


def test_a_successful_fetch_clears_a_previous_error() -> None:
    env = _env(agent_details_error="adapter_error")
    _fetch(env, _FakeAdapter({DETAILS_MD_PATH: b"# back"}))
    assert env.agent_details_error is None
    assert env.agent_details_content == "# back"


# ── refresh / post-action event ──────────────────────────────────────────


def _run_event(env, changed_files=None, *, event_meta=None, event_type=None) -> list:
    """Run handle_post_action_event against ``env``; return fetch calls."""
    calls: list = []

    async def _fake_fetch(environment, db_session=None):  # noqa: ARG001
        calls.append(environment.id)

    @contextmanager
    def _create_session():
        yield _FakeSession(env)

    meta = {"environment_id": str(env.id)}
    if changed_files is not None:
        meta["changed_files"] = changed_files
    if event_meta is not None:
        meta = event_meta
    with (
        patch.object(AgentDetailsCacheService, "fetch", side_effect=_fake_fetch),
        patch("app.core.db.create_session", _create_session),
    ):
        asyncio.run(AgentDetailsCacheService.handle_post_action_event(
                {"meta": meta, **({"type": event_type} if event_type else {})}
            )
        )
    return calls


def test_event_respects_the_rate_limit_without_a_named_path() -> None:
    env = _env()
    assert _run_event(env) == [env.id]
    AgentDetailsCacheService._mark_rate_limit(env.id)
    assert _run_event(env) == []
    assert _run_event(env, ["docs/CLI_COMMANDS.yaml"]) == []


@pytest.mark.parametrize("path", [DETAILS_HTML_PATH, DETAILS_MD_PATH])
def test_changed_files_naming_a_details_path_forces_past_the_limit(path: str) -> None:
    env = _env()
    AgentDetailsCacheService._mark_rate_limit(env.id)
    assert _run_event(env, ["skills/", path]) == [env.id]


def test_event_without_environment_id_is_ignored() -> None:
    env = _env()
    assert _run_event(env, event_meta={}) == []


def test_rate_limit_window_expires() -> None:
    env = _env()
    _mod._rate_limit_lock[env.id] = datetime.now(UTC).replace(year=2000)
    assert not AgentDetailsCacheService.is_rate_limited(env.id)


@pytest.mark.parametrize(
    "event_type",
    [
        EventType.STREAM_COMPLETED,
        EventType.STREAM_ERROR,
        EventType.STREAM_INTERRUPTED,
        EventType.CRON_COMPLETED_OK,
        EventType.CRON_ERROR,
    ],
)
def test_post_action_events_force_past_the_limit(event_type) -> None:
    env = _env()
    AgentDetailsCacheService._mark_rate_limit(env.id)
    assert _run_event(env, event_type=event_type) == [env.id]


def test_watcher_event_forces_only_for_empty_or_details_paths() -> None:
    env = _env()
    wfc = EventType.WORKSPACE_FILES_CHANGED
    AgentDetailsCacheService._mark_rate_limit(env.id)
    assert _run_event(env, [], event_type=wfc) == [env.id]
    assert _run_event(env, event_type=wfc) == [env.id]  # no changed_files at all
    assert _run_event(env, ["skills/", DETAILS_MD_PATH], event_type=wfc) == [env.id]
    assert _run_event(env, [DETAILS_HTML_PATH], event_type=wfc) == [env.id]
    assert _run_event(env, ["docs/CLI_COMMANDS.yaml"], event_type=wfc) == []


@pytest.mark.parametrize(
    "event_type", [EventType.ENVIRONMENT_ACTIVATED, EventType.CRON_TRIGGER_SESSION]
)
def test_activation_and_cron_trigger_stay_rate_limited(event_type) -> None:
    env = _env()
    AgentDetailsCacheService._mark_rate_limit(env.id)
    assert _run_event(env, event_type=event_type) == []
    assert _run_event(env, ["docs/CLI_COMMANDS.yaml"], event_type=event_type) == []


def test_event_without_type_respects_the_rate_limit() -> None:
    env = _env()
    AgentDetailsCacheService._mark_rate_limit(env.id)
    assert _run_event(env) == []


def test_fetch_bounded_times_out_and_returns_none() -> None:
    env = _env()

    class _Hang(_FakeAdapter):
        async def fetch_workspace_item_with_meta(self, path: str):
            await asyncio.sleep(5)

    with _adapter(_Hang({})):
        result = asyncio.run(
            AgentDetailsCacheService.fetch_bounded(
                env, db_session=_FakeSession(env), timeout=0.05
            )
        )
    assert result is None
    assert env.agent_details_content is None
    assert env.agent_details_error == "timeout"


def test_timeout_keeps_the_previous_copy_and_records_the_error() -> None:
    env = _env(agent_details_format="markdown", agent_details_content="# Old\n")

    class _Hang(_FakeAdapter):
        async def fetch_workspace_item_with_meta(self, path: str):
            await asyncio.sleep(5)

    with _adapter(_Hang({})):
        asyncio.run(
            AgentDetailsCacheService.fetch_bounded(
                env, db_session=_FakeSession(env), timeout=0.05
            )
        )
    assert env.agent_details_content == "# Old\n"
    assert env.agent_details_error == "timeout"
