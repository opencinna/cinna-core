"""The container half of a marketplace plugin install from its archive (T8).

Plan: docs/plans/plugin_credential_slots_plan.md §3 (P8).
``AgentEnvService._ensure_marketplace_plugin`` installs an entry that carries
``archive`` coordinates from the backend's sync-time snapshot: download with
the env token, verify the sha256, safe-extract, strip the single
``<plugin-name>/`` directory of a claude/codex archive (a skills archive is
already ``skills/<name>/``), normalise the manifest, mark the ref. When the
archive fails and the entry has ``git``, the clone path is tried.

Archives are built by the REAL backend builders (``build_tree_archive`` /
``build_skill_archive``); only HTTP and the git clone are stubbed. The
API-observable half (the manifest ``archive`` block and the env archive route)
is in ``tests/api/agents/core/agents_plugin_archive_install_test.py``. Pattern:
``tests/unit/test_skill_catalog_container_install.py``.
"""
import hashlib
import json
from pathlib import Path

import httpx
import pytest

from app.services.skills.skill_archive import (
    build_skill_archive,
    build_tree_archive,
    walk_skill_tree,
)

URL = "http://backend:8000/api/v1/llm-plugins/env/plugins/p/archive?sha256=x"
GIT = {"url": "git@github.com:acme/plugins.git", "ref": "abc123", "subdir": "plugins/odoo"}


# ── Fixtures ────────────────────────────────────────────────────────────────


def _tree(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


@pytest.fixture
def claude_archive(tmp_path: Path) -> bytes:
    """A claude plugin snapshot as the worker packs it (members ``odoo/<rel>``)."""
    src = _tree(
        tmp_path / "src-claude",
        {
            ".claude-plugin/plugin.json": json.dumps(
                {"name": "odoo", "version": "2.0", "description": "Odoo tools"}
            ),
            ".cinna-plugin/plugin.json": json.dumps({"schema": 1, "credentials": []}),
            "commands/go.md": "# go\n",
            "skills/sales/SKILL.md": "---\nname: sales\ndescription: Sells\n---\nbody\n",
        },
    )
    files, _ = walk_skill_tree(src)
    return build_tree_archive("odoo", files)


@pytest.fixture
def skills_archive(tmp_path: Path) -> bytes:
    """A skills-format entry's snapshot (members ``skills/<name>/<rel>``)."""
    src = _tree(
        tmp_path / "src-skill",
        {"SKILL.md": "---\nname: sales\ndescription: Sells\n---\nbody\n"},
    )
    files, _ = walk_skill_tree(src)
    return build_skill_archive("sales", files)


class _FakeStream:
    def __init__(self, status_code: int, payload: bytes):
        self.status_code = status_code
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_bytes(self):
        for start in range(0, len(self._payload), 64):
            yield self._payload[start : start + 64]


class _FakeHTTP:
    """Records every request and replays one canned response."""

    def __init__(self, payload: bytes, status_code: int = 200):
        self.payload = payload
        self.status_code = status_code
        self.requests: list[dict] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> "_FakeHTTP":
        recorder = self

        class _Client:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def stream(self, method, url, headers=None):
                recorder.requests.append({"url": url, "headers": headers or {}})
                return _FakeStream(recorder.status_code, recorder.payload)

        monkeypatch.setattr(httpx, "Client", _Client)
        return self


@pytest.fixture(autouse=True)
def env_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_AUTH_TOKEN", "env-token-abc")
    monkeypatch.setenv("ENV_ID", "11111111-2222-3333-4444-555555555555")


def _service(tmp_path: Path):
    from core.server.agent_env_service import AgentEnvService

    return AgentEnvService(str(tmp_path / "workspace"))


def _entry(
    archive_bytes: bytes | None,
    *,
    sha: str | None = None,
    plugin_type: str = "claude",
    plugin_name: str = "odoo",
    git: dict | None = None,
) -> dict:
    """A marketplace manifest entry the way ``build_plugin_manifest`` emits one."""
    sha = sha or (hashlib.sha256(archive_bytes).hexdigest() if archive_bytes else None)
    return {
        "marketplace_name": "acme",
        "plugin_name": plugin_name,
        "source": "marketplace",
        "plugin_type": plugin_type,
        "description": "Odoo tools",
        "git": git,
        "archive": None
        if archive_bytes is None
        else {"url": URL, "sha256": sha, "ref": sha, "description": "Odoo tools"},
        "version": "2.0",
        "commit_hash": "abc123",
    }


def _stub_git(service, monkeypatch, result=("installed", None)) -> list[dict]:
    calls: list[dict] = []

    def fake(plugin_dir, entry):
        calls.append(entry)
        return result

    monkeypatch.setattr(service, "_ensure_marketplace_git_plugin", fake)
    return calls


# ── Happy paths ─────────────────────────────────────────────────────────────


def test_claude_archive_strips_the_plugin_directory_and_marks_the_digest(
    tmp_path: Path, claude_archive: bytes, monkeypatch
) -> None:
    http = _FakeHTTP(claude_archive).install(monkeypatch)
    service = _service(tmp_path)
    git_calls = _stub_git(service, monkeypatch)
    plugin_dir = service.plugins_dir / "acme" / "odoo"
    entry = _entry(claude_archive, git=GIT)

    status, error = service._ensure_marketplace_plugin(plugin_dir, entry)

    assert (status, error) == ("installed", None)
    # <plugin-name>/ is stripped: the tree IS the plugin directory.
    assert (plugin_dir / "commands" / "go.md").is_file()
    assert (plugin_dir / "skills" / "sales" / "SKILL.md").is_file()
    assert (plugin_dir / ".cinna-plugin" / "plugin.json").is_file()
    assert not (plugin_dir / "odoo").exists()
    assert json.loads((plugin_dir / ".claude-plugin" / "plugin.json").read_text())["name"] == "odoo"
    assert (plugin_dir / ".cinna_plugin_ref").read_text().strip() == entry["archive"]["ref"]
    # The archive was used, not git; the download authenticates as the env.
    assert git_calls == []
    assert len(http.requests) == 1
    assert http.requests[0]["url"] == URL
    assert http.requests[0]["headers"]["Authorization"] == "Bearer env-token-abc"
    assert http.requests[0]["headers"]["X-Agent-Env-Id"] == (
        "11111111-2222-3333-4444-555555555555"
    )


def test_skills_archive_keeps_the_skills_layout(
    tmp_path: Path, skills_archive: bytes, monkeypatch
) -> None:
    _FakeHTTP(skills_archive).install(monkeypatch)
    service = _service(tmp_path)
    plugin_dir = service.plugins_dir / "acme" / "sales"

    status, error = service._ensure_marketplace_plugin(
        plugin_dir, _entry(skills_archive, plugin_type="skills", plugin_name="sales")
    )

    assert (status, error) == ("installed", None)
    assert (plugin_dir / "skills" / "sales" / "SKILL.md").is_file()
    # A manifest is synthesised for a tree that ships none.
    assert (plugin_dir / ".claude-plugin" / "plugin.json").is_file()


def test_a_matching_marker_skips_the_download(
    tmp_path: Path, claude_archive: bytes, monkeypatch
) -> None:
    http = _FakeHTTP(claude_archive).install(monkeypatch)
    service = _service(tmp_path)
    plugin_dir = service.plugins_dir / "acme" / "odoo"
    entry = _entry(claude_archive)
    assert service._ensure_marketplace_plugin(plugin_dir, entry) == ("installed", None)

    assert service._ensure_marketplace_plugin(plugin_dir, entry) == ("skipped", None)
    assert len(http.requests) == 1, "the archive must not be re-downloaded"


# ── Refusals and the git fallback ───────────────────────────────────────────


def test_a_checksum_mismatch_installs_nothing_without_git(
    tmp_path: Path, claude_archive: bytes, monkeypatch
) -> None:
    _FakeHTTP(claude_archive).install(monkeypatch)
    service = _service(tmp_path)
    plugin_dir = service.plugins_dir / "acme" / "odoo"

    status, error = service._ensure_marketplace_plugin(
        plugin_dir, _entry(claude_archive, sha="0" * 64)
    )

    assert status == "failed"
    assert "checksum mismatch" in error
    assert not plugin_dir.exists()


def test_archive_failure_falls_back_to_git(
    tmp_path: Path, claude_archive: bytes, monkeypatch
) -> None:
    _FakeHTTP(b"", status_code=404).install(monkeypatch)
    service = _service(tmp_path)
    git_calls = _stub_git(service, monkeypatch)
    plugin_dir = service.plugins_dir / "acme" / "odoo"

    status, error = service._ensure_marketplace_plugin(
        plugin_dir, _entry(claude_archive, git=GIT)
    )

    assert (status, error) == ("installed", None)
    assert len(git_calls) == 1 and git_calls[0]["git"] == GIT


def test_archive_and_git_both_failing_report_both_errors(
    tmp_path: Path, claude_archive: bytes, monkeypatch
) -> None:
    _FakeHTTP(claude_archive).install(monkeypatch)
    service = _service(tmp_path)
    _stub_git(service, monkeypatch, result=("failed", "clone failed: auth"))
    plugin_dir = service.plugins_dir / "acme" / "odoo"

    status, error = service._ensure_marketplace_plugin(
        plugin_dir, _entry(claude_archive, sha="0" * 64, git=GIT)
    )

    assert status == "failed"
    assert error.startswith("clone failed: auth")
    assert "(archive:" in error and "checksum mismatch" in error


def test_an_entry_without_archive_uses_git_only(
    tmp_path: Path, monkeypatch
) -> None:
    http = _FakeHTTP(b"").install(monkeypatch)
    service = _service(tmp_path)
    git_calls = _stub_git(service, monkeypatch)
    plugin_dir = service.plugins_dir / "acme" / "odoo"

    assert service._ensure_marketplace_plugin(plugin_dir, _entry(None, git=GIT)) == (
        "installed",
        None,
    )
    assert len(git_calls) == 1
    assert http.requests == []
