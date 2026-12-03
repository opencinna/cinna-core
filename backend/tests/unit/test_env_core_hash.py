"""Unit tests: env-core version and content hash (agent_env_audit_log plan D16,
D17, §3.5, §10.9).

- ``compute_core_hash`` hashes the template env-core source: stable across
  calls and copies; blind to caches, build artefacts, dot-dirs and ``VERSION``;
  sensitive to source edits, additions and renames.
- ``_read_core_version`` reads the template ``VERSION`` (``None`` when absent).
- ``_record_runtime_manifest`` stores ``live.env_core`` and keeps the stored
  value when a core reports none.
- env-core's own ``live_versions()["env_core"]`` reads its ``core/VERSION``.

The drift flag on a rebuild root (``meta.core_version_drift``) is covered
end-to-end in ``tests/api/agent_environments/test_env_audit_log.py``.
"""
import asyncio
import os
import shutil
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.models import AgentEnvironment
from app.services.environments.environment_lifecycle import (
    EnvironmentLifecycleManager,
    _read_core_version,
)
from app.services.environments.template_image_service import compute_core_hash
from tests.stubs.environment_adapter_stub import EnvironmentTestAdapter


@pytest.fixture
def core(tmp_path: Path) -> Path:
    root = tmp_path / "core"
    (root / "server").mkdir(parents=True)
    (root / "server" / "main.py").write_text("print('hi')\n")
    (root / "server" / "util.py").write_text("X = 1\n")
    (root / "agent_token.py").write_text("")
    (root / "VERSION").write_text("1.0.0\n")
    return root


def _touch_later(path: Path) -> None:
    """Make sure a changed file's mtime moves past the hash memo key."""
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))


def test_hash_is_stable_across_calls_and_copies(core: Path, tmp_path: Path) -> None:
    first = compute_core_hash(core)
    assert len(first) == 12 and all(c in "0123456789abcdef" for c in first)
    assert compute_core_hash(core) == first
    copy = tmp_path / "copy"
    shutil.copytree(core, copy)
    assert compute_core_hash(copy) == first


@pytest.mark.parametrize(
    "relpath",
    [
        "server/__pycache__/main.cpython-312.pyc",
        "server/stale.pyc",
        ".DS_Store",
        "server/.DS_Store",
        ".claude/x.json",
        "node_modules/pkg/index.js",
    ],
)
def test_ignored_files_do_not_change_the_hash(core: Path, relpath: str) -> None:
    before = compute_core_hash(core)
    target = core / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("noise")
    _touch_later(target)
    assert compute_core_hash(core) == before


def test_editing_version_does_not_change_the_hash(core: Path) -> None:
    before = compute_core_hash(core)
    (core / "VERSION").write_text("2.0.0\n")
    _touch_later(core / "VERSION")
    assert compute_core_hash(core) == before


def test_editing_a_source_file_changes_the_hash(core: Path) -> None:
    before = compute_core_hash(core)
    (core / "server" / "util.py").write_text("X = 2\n")
    _touch_later(core / "server" / "util.py")
    assert compute_core_hash(core) != before


def test_adding_a_source_file_changes_the_hash(core: Path) -> None:
    before = compute_core_hash(core)
    added = core / "server" / "new.py"
    added.write_text("Y = 1\n")
    _touch_later(added)
    assert compute_core_hash(core) != before


def test_renaming_a_source_file_changes_the_hash(core: Path) -> None:
    """Same bytes under a new name. A rename keeps every file's mtime, so the
    ``(core_dir, max mtime)`` memo must not answer with the old hash."""
    before = compute_core_hash(core)
    os.rename(core / "server" / "util.py", core / "server" / "helpers.py")
    assert compute_core_hash(core) != before


def test_deleting_an_older_source_file_changes_the_hash(core: Path) -> None:
    """Removing a file that is not the newest one leaves the max mtime alone."""
    (core / "server" / "main.py").write_text("print('newest')\n")
    _touch_later(core / "server" / "main.py")
    before = compute_core_hash(core)
    (core / "server" / "util.py").unlink()
    assert compute_core_hash(core) != before


# ── VERSION reading ──────────────────────────────────────────────────────────


def test_read_core_version(core: Path, tmp_path: Path) -> None:
    assert _read_core_version(core) == "1.0.0"
    assert _read_core_version(tmp_path / "missing") is None


# ── Live manifest env_core ───────────────────────────────────────────────────


def _record(tmp_path: Path, live: dict, stored: str | None) -> AgentEnvironment:
    adapter = EnvironmentTestAdapter()
    adapter.runtime_manifest = {"manifest": None, "live": live}
    mgr = EnvironmentLifecycleManager()
    mgr.instances_dir = tmp_path / "instances"
    mgr.templates_dir = tmp_path / "templates"
    mgr.get_adapter = lambda environment: adapter  # type: ignore[method-assign]
    env = AgentEnvironment(
        id=uuid.uuid4(), agent_id=uuid.uuid4(), env_name="general-env",
        instance_name="Default", type="docker", status="running", config={},
        env_core_version=stored,
    )
    assert asyncio.run(mgr._record_runtime_manifest(MagicMock(), env)) is True
    return env


def test_live_manifest_env_core_is_stored(tmp_path: Path) -> None:
    env = _record(tmp_path, {"opencode": None, "env_core": "1.2.3"}, stored="1.0.0")
    assert env.env_core_version == "1.2.3"


def test_missing_live_env_core_keeps_the_stored_value(tmp_path: Path) -> None:
    env = _record(tmp_path, {"opencode": None}, stored="1.0.0")
    assert env.env_core_version == "1.0.0"


# ── env-core side ────────────────────────────────────────────────────────────


def test_env_core_live_versions_reads_its_version_file(tmp_path: Path, monkeypatch) -> None:
    from core.server import runtime_manifest

    shipped = runtime_manifest.CORE_VERSION_PATH.read_text().strip()
    monkeypatch.setattr(runtime_manifest, "_live", None)
    monkeypatch.setattr(runtime_manifest, "_command_version", lambda cmd: None)
    monkeypatch.setattr(runtime_manifest, "_distribution_version", lambda name: None)
    assert runtime_manifest.live_versions()["env_core"] == shipped

    missing = tmp_path / "VERSION"
    monkeypatch.setattr(runtime_manifest, "CORE_VERSION_PATH", missing)
    monkeypatch.setattr(runtime_manifest, "_live", None)
    assert runtime_manifest.live_versions()["env_core"] is None
    missing.write_text("  3.4.5\n")
    assert runtime_manifest.core_version() == "3.4.5"
