"""``CINNA_REPOS_FILE`` and the git identity file, written by env-core before a turn
(plugin-requirements-cloud §4.4).

``core/server/repos_file.py`` turns the chat payload's ``plugin_repos`` into
``/run/cinna/repos.json`` (what the agent kit's ``cinna_repos.py`` reads), into the
identity file ``/etc/gitconfig`` includes, and into ``CINNA_REPOS_FILE`` in the
process environment. The container's paths are moved into a scratch directory.

Scenarios:
  1. An owner's payload: the file (mode, schema, ``cloned`` read from the disk),
     the identity file, the environment variable, and what ``apply`` reports
  2. ``enabled: false`` removes both files and the variable; a backend that
     doesn't know of it (no payload) changes nothing
  3. Somebody else's run: enabled, no repositories, no identity, no helper copy
  4. The kit's ``cinna_repos.py``: copied once, an existing file never touched,
     byte-equal to the kit template
  5. A write that fails leaves no stale file behind
"""
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from core.server import github_access, repos_file

ENTRY = {
    "plugin": "specs-plugin@market",
    "role": "specs",
    "url": "https://github.com/acme/specs",
    "owner": "acme",
    "name": "specs",
    "access": "write",
    "path": "app-data/repos/acme__specs",
    "status": "ready",
}
CHOSEN = {
    "plugin": "specs-plugin@market",
    "role": "shop",
    "url": None,
    "owner": None,
    "name": None,
    "access": "read",
    "path": None,
    "status": "needs_choice",
}
IDENTITY = {"name": "Octo Cat", "email": "1+octo@users.noreply.github.com"}
OWNER_RUN = {"enabled": True, "git_identity": IDENTITY, "repositories": [ENTRY, CHOSEN]}
SOMEONE_ELSES_RUN = {"enabled": True, "git_identity": None, "repositories": []}
KIT_TEMPLATE = (
    Path(__file__).parents[2]
    / "app/env-templates/platform-knowledge-env/app/workspace/knowledge/local-kit"
    / "templates/agent/scripts/cinna_repos.py"
)


@pytest.fixture
def run_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "run" / "cinna"
    monkeypatch.setattr(github_access, "RUN_DIR", path)
    monkeypatch.setattr(github_access, "REPOS_FILE", path / "repos.json")
    monkeypatch.setattr(github_access, "GIT_IDENTITY_FILE", path / "git-identity")
    # Set then removed, so the variable ``apply`` sets is undone with the test.
    monkeypatch.setenv(repos_file.REPOS_FILE_ENV, "unset")
    monkeypatch.delenv(repos_file.REPOS_FILE_ENV)
    return path


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "workspace"
    path.mkdir()
    return path


def _repos(run_dir: Path) -> dict:
    return json.loads((run_dir / "repos.json").read_text())


# ── 1. An owner's payload ───────────────────────────────────────────────────


def test_an_owners_payload_writes_the_file_the_identity_and_the_variable(
    run_dir: Path, workspace: Path
) -> None:
    (workspace / "app-data/repos/acme__specs/.git").mkdir(parents=True)

    changed = repos_file.apply(OWNER_RUN, workspace)

    assert changed is True
    assert os.environ[repos_file.REPOS_FILE_ENV] == str(run_dir / "repos.json")
    written = _repos(run_dir)
    assert written["schema"] == 1
    specs, shop = written["repositories"]
    assert specs == {**ENTRY, "cloned": True}
    assert shop == {**CHOSEN, "cloned": False}
    assert stat.S_IMODE((run_dir / "repos.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((run_dir / "git-identity").stat().st_mode) == 0o600
    assert stat.S_IMODE(run_dir.stat().st_mode) == 0o700
    assert not list(run_dir.glob(".*")), "no temporary file left behind"


def test_cloned_follows_the_disk_each_time(run_dir: Path, workspace: Path) -> None:
    repos_file.apply(OWNER_RUN, workspace)
    assert _repos(run_dir)["repositories"][0]["cloned"] is False

    (workspace / "app-data/repos/acme__specs/.git").mkdir(parents=True)
    repos_file.apply(OWNER_RUN, workspace)
    assert _repos(run_dir)["repositories"][0]["cloned"] is True

    shutil.rmtree(workspace / "app-data/repos/acme__specs")
    repos_file.apply(OWNER_RUN, workspace)
    assert _repos(run_dir)["repositories"][0]["cloned"] is False


def test_a_folder_without_git_is_not_a_clone(run_dir: Path, workspace: Path) -> None:
    (workspace / "app-data/repos/acme__specs").mkdir(parents=True)

    repos_file.apply(OWNER_RUN, workspace)

    assert _repos(run_dir)["repositories"][0]["cloned"] is False


def test_apply_reports_a_change_of_the_variable_only_once(run_dir: Path, workspace: Path) -> None:
    """Engines already running have the old environment only when it changed."""
    assert repos_file.apply(OWNER_RUN, workspace) is True
    assert repos_file.apply(OWNER_RUN, workspace) is False
    assert repos_file.apply(SOMEONE_ELSES_RUN, workspace) is False
    assert repos_file.apply({"enabled": False}, workspace) is True
    assert repos_file.apply({"enabled": False}, workspace) is False
    assert repos_file.apply(OWNER_RUN, workspace) is True


def test_the_identity_file_means_exactly_the_name_and_email_even_for_hostile_ones(
    run_dir: Path, workspace: Path
) -> None:
    identity = {
        "name": 'Ev "Quote" \\ Back\nslash\tTab [x] # not a comment',
        "email": "a+b@users.noreply.github.com",
    }
    repos_file.apply({"enabled": True, "git_identity": identity, "repositories": []}, workspace)

    if shutil.which("git"):
        name = subprocess.run(
            ["git", "config", "-f", str(run_dir / "git-identity"), "--get", "user.name"],
            capture_output=True, text=True, check=True,
        ).stdout.rstrip("\n")
        email = subprocess.run(
            ["git", "config", "-f", str(run_dir / "git-identity"), "--get", "user.email"],
            capture_output=True, text=True, check=True,
        ).stdout.rstrip("\n")
        assert name == 'Ev "Quote" \\ Back slash Tab [x] # not a comment'
        assert email == identity["email"]
    assert (run_dir / "git-identity").read_text().count("\n") == 3, "one line per value"


def test_a_payload_without_an_identity_removes_the_last_ones(run_dir: Path, workspace: Path) -> None:
    repos_file.apply(OWNER_RUN, workspace)
    assert (run_dir / "git-identity").exists()

    repos_file.apply({**OWNER_RUN, "git_identity": None}, workspace)

    assert not (run_dir / "git-identity").exists()
    assert (run_dir / "repos.json").exists()


# ── 2. Off, and an old backend ──────────────────────────────────────────────


def test_disabled_removes_both_files_and_the_variable(run_dir: Path, workspace: Path) -> None:
    repos_file.apply(OWNER_RUN, workspace)

    changed = repos_file.apply({"enabled": False}, workspace)

    assert changed is True
    assert not (run_dir / "repos.json").exists()
    assert not (run_dir / "git-identity").exists()
    assert repos_file.REPOS_FILE_ENV not in os.environ


def test_disabled_with_nothing_there_is_quiet(run_dir: Path, workspace: Path) -> None:
    assert repos_file.apply({"enabled": False}, workspace) is False
    assert not run_dir.exists(), "off creates nothing"


@pytest.mark.parametrize("payload", [None, "enabled", ["enabled"], 1, True])
def test_a_backend_that_sends_no_such_payload_changes_nothing(
    run_dir: Path, workspace: Path, payload: object
) -> None:
    """An old backend sends no key: whatever the last turn left stays as it was."""
    repos_file.apply(OWNER_RUN, workspace)
    before = (run_dir / "repos.json").read_bytes(), (run_dir / "git-identity").read_bytes()

    assert repos_file.apply(payload, workspace) is False

    assert ((run_dir / "repos.json").read_bytes(), (run_dir / "git-identity").read_bytes()) == before
    assert os.environ[repos_file.REPOS_FILE_ENV] == str(run_dir / "repos.json")


def test_a_payload_that_is_an_empty_object_counts_as_off(run_dir: Path, workspace: Path) -> None:
    repos_file.apply(OWNER_RUN, workspace)

    assert repos_file.apply({}, workspace) is True
    assert not (run_dir / "repos.json").exists()


# ── 3. Somebody else's run ──────────────────────────────────────────────────


def test_someone_elses_run_gets_enabled_with_no_names_and_no_identity(
    run_dir: Path, workspace: Path
) -> None:
    """The file is one per container: the owner's repositories are overwritten by
    nothing, so a run of somebody else cannot read them."""
    repos_file.apply(OWNER_RUN, workspace)
    assert "acme__specs" in (run_dir / "repos.json").read_text()

    repos_file.apply(SOMEONE_ELSES_RUN, workspace)

    assert _repos(run_dir) == {"schema": 1, "repositories": []}
    assert "acme" not in (run_dir / "repos.json").read_text()
    assert not (run_dir / "git-identity").exists()
    assert os.environ[repos_file.REPOS_FILE_ENV] == str(run_dir / "repos.json")

    fresh = workspace.parent / "fresh-workspace"
    fresh.mkdir()
    repos_file.apply(SOMEONE_ELSES_RUN, fresh)
    assert not (fresh / "scripts").exists(), "no helper for a run that names nothing"


# ── 4. The kit's helper ─────────────────────────────────────────────────────


def test_the_helper_is_copied_byte_for_byte_when_a_repository_is_listed(
    run_dir: Path, workspace: Path
) -> None:
    repos_file.apply(OWNER_RUN, workspace)

    copy = workspace / "scripts" / "cinna_repos.py"
    assert copy.read_bytes() == repos_file.HELPER_SOURCE.read_bytes()


def test_an_existing_helper_file_is_never_touched(run_dir: Path, workspace: Path) -> None:
    (workspace / "scripts").mkdir()
    mine = workspace / "scripts" / "cinna_repos.py"
    mine.write_text("# the agent's own version\n")
    os.utime(mine, (1_000_000, 1_000_000))

    repos_file.apply(OWNER_RUN, workspace)
    repos_file.apply(OWNER_RUN, workspace)

    assert mine.read_text() == "# the agent's own version\n"
    assert mine.stat().st_mtime == 1_000_000


def test_a_helper_the_agent_changed_after_the_copy_stays_changed(
    run_dir: Path, workspace: Path
) -> None:
    repos_file.apply(OWNER_RUN, workspace)
    copy = workspace / "scripts" / "cinna_repos.py"
    copy.write_text("# edited\n")

    repos_file.apply(OWNER_RUN, workspace)

    assert copy.read_text() == "# edited\n"


def test_no_helper_when_no_repository_is_listed(run_dir: Path, workspace: Path) -> None:
    repos_file.apply({"enabled": True, "git_identity": IDENTITY, "repositories": []}, workspace)

    assert not (workspace / "scripts").exists()
    assert (run_dir / "repos.json").exists()


def test_an_unwritable_scripts_folder_does_not_fail_the_turn(
    run_dir: Path, workspace: Path
) -> None:
    (workspace / "scripts").write_text("a file, not a folder")

    assert repos_file.apply(OWNER_RUN, workspace) is True

    assert (run_dir / "repos.json").exists()
    assert (workspace / "scripts").read_text() == "a file, not a folder"


def test_the_image_copy_equals_the_kit_template() -> None:
    """The agent's copy must be the kit's: skills rely on its codes and sentences."""
    assert KIT_TEMPLATE.is_file()
    assert repos_file.HELPER_SOURCE.read_bytes() == KIT_TEMPLATE.read_bytes()


def test_the_copied_helper_reads_the_file_it_was_written_for(
    run_dir: Path, workspace: Path
) -> None:
    """The two ends agree: env-core's file is what ``cinna_repos.py`` understands."""
    (workspace / "app-data/repos/acme__specs/.git").mkdir(parents=True)
    repos_file.apply(OWNER_RUN, workspace)
    helper = workspace / "scripts" / "cinna_repos.py"

    env = {**os.environ, repos_file.REPOS_FILE_ENV: str(run_dir / "repos.json")}

    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["python3", "-I", str(helper), *args],
            capture_output=True, text=True, timeout=60, env=env, cwd=workspace, check=False,
        )

    ready = run("require", "specs")
    assert ready.returncode == 0, ready.stderr
    assert json.loads(ready.stdout)["path"] == "app-data/repos/acme__specs"
    unchosen = run("require", "shop")
    assert unchosen.returncode == 1
    assert "hasn't been chosen yet" in unchosen.stderr


# ── 5. A write that fails ───────────────────────────────────────────────────


def test_a_failed_write_raises_and_leaves_no_stale_list_of_repositories(
    run_dir: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Better none than the last run's, which may name somebody's repositories."""
    repos_file.apply(OWNER_RUN, workspace)
    assert (run_dir / "repos.json").exists()

    def broken(path: Path, text: str, mode: int) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(github_access, "write_atomically", broken)

    with pytest.raises(OSError):
        repos_file.apply(SOMEONE_ELSES_RUN, workspace)

    assert not (run_dir / "repos.json").exists()


def test_write_atomically_replaces_in_one_step_and_cleans_up_when_it_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "dir" / "file"
    github_access.write_atomically(target, "one", 0o600)
    github_access.write_atomically(target, "two", 0o600)
    assert target.read_text() == "two"
    assert [p.name for p in target.parent.iterdir()] == ["file"]

    def boom(*args: object) -> None:
        raise OSError("no")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        github_access.write_atomically(target, "three", 0o600)
    assert target.read_text() == "two"
    assert [p.name for p in target.parent.iterdir()] == ["file"]
