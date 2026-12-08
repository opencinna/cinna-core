"""Unit tests: ``core.agent_token`` (env-core agent auth token read at use time).

Plan: docs/plans/agent_container_keep_on_start_plan.md §10 P1.
"""
import logging
import os

import pytest

from core import agent_token as at


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv(at.TOKEN_FILE_ENV, raising=False)
    monkeypatch.delenv(at.TOKEN_ENV, raising=False)
    monkeypatch.setattr(at, "_last_logged_failure", None)


def _file(tmp_path, monkeypatch, content: str | None):
    path = tmp_path / "agent_token"
    if content is not None:
        path.write_text(content)
    monkeypatch.setenv(at.TOKEN_FILE_ENV, str(path))
    return path


def test_env_only_mode_returns_env_value(monkeypatch):
    monkeypatch.setenv(at.TOKEN_ENV, "env-tok")
    assert not at.file_mode()
    assert at.current_agent_token() == "env-tok"
    assert at.token_required() is True


def test_nothing_configured_returns_empty_and_not_required():
    assert not at.file_mode()
    assert at.current_agent_token() == ""
    assert at.token_required() is False


def test_file_mode_reads_and_strips_file(tmp_path, monkeypatch):
    _file(tmp_path, monkeypatch, "  file-tok\n")
    assert at.file_mode()
    assert at.current_agent_token() == "file-tok"


def test_file_wins_over_env_var(tmp_path, monkeypatch):
    _file(tmp_path, monkeypatch, "file-tok")
    monkeypatch.setenv(at.TOKEN_ENV, "stale-env")
    assert at.current_agent_token() == "file-tok"


def test_rewritten_file_is_picked_up_on_next_call(tmp_path, monkeypatch):
    path = _file(tmp_path, monkeypatch, "tok-1")
    assert at.current_agent_token() == "tok-1"
    path.write_text("tok-2\n")
    assert at.current_agent_token() == "tok-2"


def test_missing_file_returns_empty_and_token_required(tmp_path, monkeypatch):
    _file(tmp_path, monkeypatch, None)
    assert at.current_agent_token() == ""
    assert at.token_required() is True


def test_empty_file_returns_empty_and_token_required(tmp_path, monkeypatch):
    _file(tmp_path, monkeypatch, " \n")
    assert at.current_agent_token() == ""
    assert at.token_required() is True


def test_failure_logged_once_per_distinct_failure(tmp_path, monkeypatch, caplog):
    # Kept enabled explicitly so the test does not depend on earlier tests' logging state.
    monkeypatch.setattr(at.logger, "disabled", False)
    path = _file(tmp_path, monkeypatch, None)
    with caplog.at_level(logging.ERROR, logger=at.logger.name):
        at.current_agent_token()
        at.current_agent_token()
        assert len(caplog.records) == 1
        path.write_text("")  # a different failure: empty instead of unreadable
        at.current_agent_token()
        at.current_agent_token()
        assert len(caplog.records) == 2
        path.write_text("ok")  # recovery resets, same failure logs again later
        assert at.current_agent_token() == "ok"
        path.unlink()
        at.current_agent_token()
        assert len(caplog.records) == 3


def test_export_to_environ_sets_token_in_file_mode(tmp_path, monkeypatch):
    path = _file(tmp_path, monkeypatch, "tok-1")
    monkeypatch.setenv(at.TOKEN_ENV, "old")
    at.export_to_environ()
    assert os.environ[at.TOKEN_ENV] == "tok-1"
    path.write_text("tok-2")
    at.export_to_environ()
    assert os.environ[at.TOKEN_ENV] == "tok-2"


def test_export_to_environ_keeps_environ_when_file_unreadable(tmp_path, monkeypatch):
    _file(tmp_path, monkeypatch, None)
    monkeypatch.setenv(at.TOKEN_ENV, "kept")
    at.export_to_environ()
    assert os.environ[at.TOKEN_ENV] == "kept"


def test_export_to_environ_is_noop_without_file_mode(monkeypatch):
    monkeypatch.setenv(at.TOKEN_ENV, "env-tok")
    at.export_to_environ()
    assert os.environ[at.TOKEN_ENV] == "env-tok"
    monkeypatch.delenv(at.TOKEN_ENV)
    at.export_to_environ()
    assert at.TOKEN_ENV not in os.environ


class _RecordingEnviron(dict):
    """An ``os.environ`` stand-in that counts writes."""

    def __init__(self, *args):
        super().__init__(*args)
        self.writes: list[str] = []

    def __setitem__(self, key, value):
        self.writes.append(key)
        super().__setitem__(key, value)


def test_export_to_environ_writes_only_when_the_token_changed(tmp_path, monkeypatch):
    path = tmp_path / "agent_token"
    path.write_text("tok-1")
    environ = _RecordingEnviron({at.TOKEN_FILE_ENV: str(path)})
    monkeypatch.setattr(at.os, "environ", environ)

    at.export_to_environ()
    at.export_to_environ()
    assert environ.writes == [at.TOKEN_ENV]

    path.write_text("tok-2")
    at.export_to_environ()
    assert environ.writes == [at.TOKEN_ENV, at.TOKEN_ENV]
    assert environ[at.TOKEN_ENV] == "tok-2"
