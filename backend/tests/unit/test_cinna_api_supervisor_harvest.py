"""Unit tests: stale-spec fixes in the env-core agent_api supervisor and watcher.

F1: ``AgentApiSupervisor.harvest_spec`` must not be blocked by a ``_boot_error``
left by an earlier failed harvest or child crash. F3: the agent_api reload
watcher must also react to a ``requirements.txt``-only change. All subprocesses
are fakes; nothing shells out to a real harvest.
"""
from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from core.cinna_api import supervisor as sup_mod


class _FakeProc:
    def __init__(self, stdout: bytes = b"", stderr: bytes = b""):
        self._out, self._err = stdout, stderr

    async def communicate(self):
        return self._out, self._err


def _ok_proc(spec: dict | None = None) -> _FakeProc:
    return _FakeProc(json.dumps({"ok": True, "spec": spec or {"paths": {"/v2": {}}}}).encode())


@pytest.fixture
def launches(monkeypatch):
    """Record harvest subprocess launches; the proc to return is ``launches.proc``."""
    state = SimpleNamespace(calls=[], proc=_ok_proc())

    async def fake_exec(*args, **kwargs):
        state.calls.append(args)
        return state.proc

    monkeypatch.setattr(sup_mod.asyncio, "create_subprocess_exec", fake_exec)
    return state


@pytest.fixture
def sup(monkeypatch):
    s = sup_mod.AgentApiSupervisor()
    monkeypatch.setattr(s, "_purge_source_pycache", lambda: None)

    async def no_venv():
        return None

    monkeypatch.setattr(s, "_ensure_venv", no_venv)
    return s


def test_stale_boot_error_does_not_block_fresh_harvest(sup, launches):
    sup._boot_error = "SyntaxError: stale error from an earlier half-synced file"
    spec = asyncio.run(sup.harvest_spec())
    assert spec == {"paths": {"/v2": {}}}
    assert len(launches.calls) == 1


def test_successful_harvest_clears_boot_error(sup, launches):
    sup._boot_error = "old failure"
    asyncio.run(sup.harvest_spec())
    assert sup._boot_error is None


def test_fresh_harvest_failure_records_its_own_error(sup, launches):
    sup._boot_error = "old failure"
    launches.proc = _FakeProc(
        json.dumps({"ok": False, "error": "ImportError: new problem", "traceback": "tb"}).encode()
    )
    with pytest.raises(RuntimeError, match="new problem"):
        asyncio.run(sup.harvest_spec())
    assert sup._boot_error == "ImportError: new problem"
    assert len(launches.calls) == 1


def test_harvest_without_json_records_fresh_error(sup, launches):
    sup._boot_error = "old failure"
    launches.proc = _FakeProc(b"garbage", b"boom on stderr")
    with pytest.raises(RuntimeError, match="no JSON"):
        asyncio.run(sup.harvest_spec())
    assert "boom on stderr" in sup._boot_error
    assert "old failure" not in sup._boot_error


def test_venv_install_failure_aborts_without_harvest(sup, launches):
    async def failing_venv():
        raise sup_mod.VenvSetupError("pip install failed: no such package")

    sup._ensure_venv = failing_venv
    with pytest.raises(RuntimeError, match="pip install failed"):
        asyncio.run(sup.harvest_spec())
    assert launches.calls == []
    assert sup._boot_error == "pip install failed: no such package"


def test_run_bounded_failure_through_real_ensure_venv_aborts_harvest(
    sup, launches, monkeypatch, tmp_path
):
    req = tmp_path / "requirements.txt"
    req.write_text("nonexistent-pkg\n")
    monkeypatch.setattr(sup_mod, "REQUIREMENTS_FILE", req)
    monkeypatch.setattr(sup_mod, "AGENT_API_VENV", tmp_path / ".venv")
    monkeypatch.setattr(sup_mod, "_VENV_REQ_HASH_FILE", tmp_path / ".venv" / "hash")

    async def failing_run(cmd, what):
        return "uv exploded"

    monkeypatch.setattr(sup, "_run_bounded", failing_run)
    # Undo the fixture's stub so the real _ensure_venv runs.
    monkeypatch.setattr(sup, "_ensure_venv", sup_mod.AgentApiSupervisor._ensure_venv.__get__(sup))
    with pytest.raises(RuntimeError, match="uv exploded"):
        asyncio.run(sup.harvest_spec())
    assert launches.calls == []
    assert sup._boot_error == "uv exploded"


def test_unexpected_venv_exception_aborts_without_harvest(sup, launches):
    async def raising_venv():
        raise OSError("disk full")

    sup._ensure_venv = raising_venv
    with pytest.raises(RuntimeError, match="venv setup failed: disk full"):
        asyncio.run(sup.harvest_spec())
    assert launches.calls == []


def test_boot_error_written_while_venv_awaited_does_not_abort_harvest(sup, launches):
    """A concurrent writer (``_drain_stderr``) must not look like an install failure."""

    async def venv_with_concurrent_writer():
        await asyncio.sleep(0)
        sup._boot_error = "RuntimeError: child logged a 500 Traceback"
        return None

    sup._ensure_venv = venv_with_concurrent_writer
    spec = asyncio.run(sup.harvest_spec())
    assert spec == {"paths": {"/v2": {}}}
    assert len(launches.calls) == 1
    assert sup._boot_error is None


def test_spawn_records_venv_setup_error_and_does_not_spawn_child(sup, launches):
    async def failing_venv():
        raise sup_mod.VenvSetupError("install broke")

    async def no_stop():
        return None

    sup._ensure_venv = failing_venv
    sup._stop_child = no_stop
    asyncio.run(sup._spawn())
    assert sup._boot_error == "install broke"
    assert launches.calls == []
    assert sup._process is None


def test_child_drops_open_streams_before_a_stop_gives_up_on_it(sup, launches, monkeypatch):
    """uvicorn waits for open streams forever by default: a reload then hangs, and
    a stop kills only the reloader and orphans the streaming worker."""
    monkeypatch.setattr(sup, "_drain_stderr", AsyncMock())
    asyncio.run(sup._spawn())
    [args] = launches.calls
    graceful = int(args[args.index("--timeout-graceful-shutdown") + 1])
    assert 0 < graceful < sup_mod.STOP_TIMEOUT


def test_concurrent_harvests_never_overlap(sup, monkeypatch):
    state = SimpleNamespace(active=0, peak=0, runs=0)

    async def slow_exec(*args, **kwargs):
        state.active += 1
        state.peak = max(state.peak, state.active)
        state.runs += 1
        await asyncio.sleep(0.02)
        state.active -= 1
        return _ok_proc()

    monkeypatch.setattr(sup_mod.asyncio, "create_subprocess_exec", slow_exec)

    async def go():
        return await asyncio.gather(sup.harvest_spec(), sup.harvest_spec())

    results = asyncio.run(go())
    assert state.runs == 2
    assert state.peak == 1
    assert all(r == {"paths": {"/v2": {}}} for r in results)


# --------------------------------------------------------------------------- #
# R8: _ensure_venv is serialized by _venv_lock                                  #
# --------------------------------------------------------------------------- #


@pytest.fixture
def real_venv(sup, monkeypatch, tmp_path):
    """Run the real ``_ensure_venv`` against a tmp tree with a fake ``_run_bounded``."""
    venv = tmp_path / ".venv"
    req = tmp_path / "requirements.txt"
    req.write_text("httpx\n")
    monkeypatch.setattr(sup_mod, "REQUIREMENTS_FILE", req)
    monkeypatch.setattr(sup_mod, "AGENT_API_VENV", venv)
    monkeypatch.setattr(sup_mod, "_VENV_REQ_HASH_FILE", venv / ".cinna_req_sha256")
    monkeypatch.setattr(
        sup, "_ensure_venv", sup_mod.AgentApiSupervisor._ensure_venv.__get__(sup)
    )

    state = SimpleNamespace(active=0, peak=0, cmds=[], exec_calls=[])

    async def fake_run_bounded(cmd, what):
        state.active += 1
        state.peak = max(state.peak, state.active)
        state.cmds.append(what)
        await asyncio.sleep(0.02)
        if what == "create venv":
            (venv / "bin").mkdir(parents=True, exist_ok=True)
            (venv / "bin" / "python").write_text("")
        state.active -= 1
        return None

    monkeypatch.setattr(sup, "_run_bounded", fake_run_bounded)
    return state


def test_concurrent_ensure_venv_never_overlap_and_second_reuses_venv(sup, real_venv):
    async def go():
        return await asyncio.gather(sup._ensure_venv(), sup._ensure_venv())

    first, second = asyncio.run(go())
    assert first == second
    assert real_venv.peak == 1
    # One build only (create + install); the second call hit the hash marker.
    assert real_venv.cmds == ["create venv", "install requirements"]


def test_spawn_concurrent_with_harvest_builds_venv_once(sup, real_venv, monkeypatch):
    async def fake_exec(*args, **kwargs):
        if "core.cinna_api.harvest" in args:
            return _ok_proc()
        raise OSError("child launch stubbed")

    async def no_stop():
        return None

    monkeypatch.setattr(sup_mod.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(sup, "_stop_child", no_stop)

    async def go():
        return await asyncio.gather(
            sup._spawn(), sup.harvest_spec(), return_exceptions=True
        )

    spawn_result, harvest_result = asyncio.run(go())
    assert harvest_result == {"paths": {"/v2": {}}}
    assert isinstance(spawn_result, OSError)  # got past the venv to the stubbed launch
    assert real_venv.peak == 1
    assert real_venv.cmds == ["create venv", "install requirements"]


# --------------------------------------------------------------------------- #
# F3: reload watcher fingerprints requirements.txt                              #
# --------------------------------------------------------------------------- #


def _run_watcher(monkeypatch, api_dir, mutate) -> int:
    """Drive ``_agent_api_reload_watcher`` and return the notify count.

    ``mutate(tick, api_dir)`` runs on each fake poll sleep (tick 1, 2, ...) to
    edit the tree; the watcher is cancelled on tick 9. The startup notify for a
    non-empty tree lands on tick 2.
    """
    from core import main as core_main

    monkeypatch.setattr(sup_mod, "AGENT_API_DIR", api_dir)
    monkeypatch.setattr(sup_mod, "REQUIREMENTS_FILE", api_dir / "requirements.txt")
    monkeypatch.setattr(sup_mod, "POLICY_FILE", api_dir / "policy.yaml")
    monkeypatch.setattr(sup_mod, "AGENT_API_VENV", api_dir / ".venv")

    notified = []

    async def fake_notify():
        notified.append(1)

    monkeypatch.setattr(sup_mod.agent_api_supervisor, "notify_backend_reload", fake_notify)

    ticks = {"n": 0}

    async def fake_sleep(_):
        ticks["n"] += 1
        if ticks["n"] > 9:
            raise asyncio.CancelledError
        mutate(ticks["n"], api_dir)

    monkeypatch.setattr(core_main.asyncio, "sleep", fake_sleep)

    async def go():
        try:
            await core_main._agent_api_reload_watcher()
        except asyncio.CancelledError:
            pass

    asyncio.run(go())
    return len(notified)


def _bump(path, delta=100):
    st = path.stat()
    os.utime(path, (st.st_atime, st.st_mtime + delta))


def _tree(tmp_path, **files):
    api_dir = tmp_path / "agent_api"
    api_dir.mkdir()
    for name, text in files.items():
        (api_dir / name).write_text(text)
    return api_dir


def test_watcher_notifies_once_at_startup_for_non_empty_tree(monkeypatch, tmp_path):
    api_dir = _tree(tmp_path, **{"orders.py": "x = 1\n"})
    assert _run_watcher(monkeypatch, api_dir, lambda *a: None) == 1


def test_watcher_does_not_notify_for_empty_dir(monkeypatch, tmp_path):
    api_dir = _tree(tmp_path)
    assert _run_watcher(monkeypatch, api_dir, lambda *a: None) == 0


def test_watcher_does_not_notify_for_missing_dir(monkeypatch, tmp_path):
    assert _run_watcher(monkeypatch, tmp_path / "absent", lambda *a: None) == 0


def test_watcher_notifies_on_requirements_only_change(monkeypatch, tmp_path):
    api_dir = _tree(tmp_path, **{"orders.py": "x = 1\n"})

    def mutate(tick, d):
        if tick == 5:  # after the startup notify
            (d / "requirements.txt").write_text("httpx\n")

    assert _run_watcher(monkeypatch, api_dir, mutate) == 2


def test_watcher_notifies_when_requirements_mtime_changes(monkeypatch, tmp_path):
    api_dir = _tree(tmp_path, **{"requirements.txt": "httpx\n"})

    def mutate(tick, d):
        if tick == 5:
            _bump(d / "requirements.txt")

    assert _run_watcher(monkeypatch, api_dir, mutate) == 2


def test_watcher_notifies_on_policy_yaml_only_change(monkeypatch, tmp_path):
    api_dir = _tree(tmp_path, **{"orders.py": "x = 1\n", "policy.yaml": "read_only: false\n"})

    def mutate(tick, d):
        if tick == 5:
            _bump(d / "policy.yaml")

    assert _run_watcher(monkeypatch, api_dir, mutate) == 2


def test_watcher_ignores_changes_under_isolated_venv(monkeypatch, tmp_path):
    api_dir = _tree(tmp_path, **{"orders.py": "x = 1\n"})
    site = api_dir / ".venv" / "lib" / "site-packages"
    site.mkdir(parents=True)
    (site / "dep.py").write_text("y = 1\n")

    def mutate(tick, d):
        if tick == 5:
            _bump(site / "dep.py")
        if tick == 6:
            (site / "new_dep.py").write_text("z = 1\n")

    assert _run_watcher(monkeypatch, api_dir, mutate) == 1  # startup only


def test_watcher_does_not_notify_again_without_changes(monkeypatch, tmp_path):
    api_dir = _tree(tmp_path, **{"requirements.txt": "httpx\n", "orders.py": "x = 1\n"})
    assert _run_watcher(monkeypatch, api_dir, lambda *a: None) == 1
