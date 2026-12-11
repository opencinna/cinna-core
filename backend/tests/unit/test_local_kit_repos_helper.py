"""Kit repositories helper (``templates/agent/scripts/cinna_repos.py``).

The host writes the JSON file named by ``CINNA_REPOS_FILE``; a plugin's skill asks
this helper for a repository by role. The codes and sentences are a contract:
skills relay them to the user word for word, so they are pinned exactly.

The script is located like ``test_local_kit_credentials_reader.py`` locates its
own: ``$LOCAL_AGENT_KIT_DIR``, the repo checkout, then the synced snapshot.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest


def _find_script() -> Path | None:
    rel = Path("templates") / "agent" / "scripts" / "cinna_repos.py"
    override = os.environ.get("LOCAL_AGENT_KIT_DIR")
    if override:
        candidate = Path(override) / rel
        return candidate if candidate.is_file() else None
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "docs" / "local_agent_kit" / rel
        if candidate.is_file():
            return candidate
    snapshot = (
        here.parents[2]
        / "app"
        / "env-templates"
        / "platform-knowledge-env"
        / "app"
        / "workspace"
        / "knowledge"
        / "local-kit"
        / rel
    )
    return snapshot if snapshot.is_file() else None


SCRIPT = _find_script()
if SCRIPT is None:
    pytest.skip("cinna_repos.py not found in any kit copy", allow_module_level=True)

ENV = "CINNA_REPOS_FILE"
THEN = "Finish setup by the message box, then say continue."
NOT_CHOSEN = f"The specs repository hasn't been chosen yet. {THEN}"
NOT_CONNECTED = f"The specs repository isn't connected yet. {THEN}"
NOT_IN_CINNA = "Cinna doesn't provide repositories here, so the plugin's own instructions apply."
UNREADABLE = "Cinna's repository list couldn't be read. Say continue to try again."
UNSUPPORTED = (
    "Cinna's repository list is newer than this agent's helper. "
    "Update the agent's scripts/cinna_repos.py from the kit."
)
UNKNOWN_ROLE = "No plugin of this agent declares a repository named 'specs'."


@pytest.fixture
def helper(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(ENV, raising=False)
    spec = importlib.util.spec_from_file_location("cinna_repos_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def repos_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Write the host's file (text or a JSON document) and point the variable at it."""

    def write(content: Any) -> Path:
        path = tmp_path / "repos.json"
        text = content if isinstance(content, str) else json.dumps(content)
        path.write_text(text, encoding="utf-8")
        monkeypatch.setenv(ENV, str(path))
        return path

    return write


def _entry(**overrides: Any) -> dict[str, Any]:
    return {
        "plugin": "code-review@team-plugins",
        "role": "specs",
        "url": "https://github.com/Example/Specs",
        "owner": "Example",
        "name": "Specs",
        "access": "read",
        "path": "app-data/repos/Example__Specs",
        "cloned": False,
        "status": "ready",
    } | overrides


def _doc(*entries: Any) -> dict[str, Any]:
    return {"schema": 1, "repositories": list(entries)}


def _refused(helper, role: str = "specs", plugin: str | None = None):
    with pytest.raises(helper.RepoError) as caught:
        helper.require_repo(role, plugin)
    return caught.value


def test_the_version_is_readable_and_the_error_is_a_runtime_error(helper) -> None:
    assert helper.HELPER_VERSION == "1.40.0"
    assert helper.REPOS_FILE_ENV == ENV
    assert issubclass(helper.RepoError, RuntimeError)


# -- require_repo: one entry ---------------------------------------------------


@pytest.mark.parametrize("status", ["ready", "unknown"])
def test_a_usable_repository_is_returned_unchanged(helper, repos_file, status) -> None:
    entry = _entry(status=status, extra="kept")
    repos_file(_doc(entry))
    assert helper.require_repo("specs") == entry


@pytest.mark.parametrize(
    "status, code, message",
    [
        ("needs_choice", "needs_choice", NOT_CHOSEN),
        ("needs_sign_in", "needs_sign_in", NOT_CONNECTED),
        (
            "needs_reconnect",
            "needs_reconnect",
            f"The sign-in for the specs repository has expired. {THEN}",
        ),
        (
            "needs_access",
            "needs_access",
            f"Cinna doesn't have access to the specs repository yet. {THEN}",
        ),
        (
            "unsupported_host",
            "unsupported_host",
            "The specs repository is on a host Cinna can't connect to yet. "
            "Only GitHub repositories work for now.",
        ),
        ("something_new", "not_ready", NOT_CONNECTED),
        (None, "not_ready", NOT_CONNECTED),
        (["ready"], "not_ready", NOT_CONNECTED),
    ],
)
def test_a_status_that_is_not_usable_is_refused(helper, repos_file, status, code, message) -> None:
    repos_file(_doc(_entry(status=status)))
    err = _refused(helper)
    assert (err.code, err.role, str(err)) == (code, "specs", message)


def test_a_missing_status_is_not_ready(helper, repos_file) -> None:
    entry = _entry()
    del entry["status"]
    repos_file(_doc(entry))
    err = _refused(helper)
    assert (err.code, str(err)) == ("not_ready", NOT_CONNECTED)


@pytest.mark.parametrize("status", ["ready", "unknown", "needs_access", "something_new"])
def test_a_null_url_means_not_chosen_whatever_the_status(helper, repos_file, status) -> None:
    repos_file(_doc(_entry(url=None, owner=None, name=None, path=None, status=status)))
    err = _refused(helper)
    assert (err.code, str(err)) == ("needs_choice", NOT_CHOSEN)


# -- require_repo: which entry -------------------------------------------------


def test_an_undeclared_role_is_refused(helper, repos_file) -> None:
    repos_file(_doc(_entry(role="product")))
    err = _refused(helper)
    assert (err.code, err.role, str(err)) == ("unknown_role", "specs", UNKNOWN_ROLE)


def test_a_role_of_two_plugins_is_refused_until_the_plugin_is_named(helper, repos_file) -> None:
    ours = _entry()
    theirs = _entry(plugin="spec-writer@team-plugins", url="https://github.com/example/other")
    repos_file(_doc(ours, theirs))
    err = _refused(helper)
    assert (err.code, err.role, str(err)) == (
        "ambiguous_role",
        "specs",
        "Several plugins of this agent declare a repository named 'specs' "
        "(code-review@team-plugins, spec-writer@team-plugins). Name the plugin as well.",
    )
    assert helper.require_repo("specs", plugin="spec-writer") == theirs
    assert helper.require_repo("specs", plugin="code-review@team-plugins") == ours
    # A prefix or another marketplace is not the plugin.
    for plugin in ("spec", "code-review@other"):
        assert str(_refused(helper, plugin=plugin)) == UNKNOWN_ROLE


def test_a_short_plugin_name_of_two_marketplaces_is_still_ambiguous(helper, repos_file) -> None:
    other = _entry(plugin="code-review@other")
    repos_file(_doc(_entry(), other))
    assert _refused(helper, plugin="code-review").code == "ambiguous_role"
    assert helper.require_repo("specs", plugin="code-review@other") == other


# -- the file ------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, ""])
def test_no_variable_means_not_in_cinna(helper, monkeypatch, value) -> None:
    if value is not None:
        monkeypatch.setenv(ENV, value)
    for call in (helper.list_repos, lambda: helper.require_repo("specs")):
        with pytest.raises(helper.RepoError) as caught:
            call()
        assert (caught.value.code, str(caught.value)) == ("not_in_cinna", NOT_IN_CINNA)


def test_a_missing_file_is_unreadable(helper, monkeypatch, tmp_path: Path) -> None:
    for location in (tmp_path / "gone.json", tmp_path):
        monkeypatch.setenv(ENV, str(location))
        err = _refused(helper)
        assert (err.code, str(err)) == ("repos_file_unreadable", UNREADABLE)


@pytest.mark.parametrize(
    "content",
    ["", "{not json", "[]", "null", {"schema": 1}, {"schema": 1, "repositories": {}}],
    ids=["empty", "not_json", "a_list", "null", "no_repositories", "repositories_not_a_list"],
)
def test_a_malformed_file_is_unreadable(helper, repos_file, content) -> None:
    repos_file(content)
    err = _refused(helper)
    assert (err.code, str(err)) == ("repos_file_unreadable", UNREADABLE)


@pytest.mark.parametrize("schema", [2, "1", True, 1.0, None])
def test_another_schema_is_unsupported_even_when_the_rest_changed(
    helper, repos_file, schema
) -> None:
    repos_file({"schema": schema, "repositories": {"shape": "changed"}})
    err = _refused(helper)
    assert (err.code, str(err)) == ("repos_file_unsupported", UNSUPPORTED)


def test_list_repos_returns_every_entry_whatever_its_status(helper, repos_file) -> None:
    ready, waiting = _entry(), _entry(role="product", url=None, status="needs_choice")
    repos_file(_doc(ready, "junk", _entry(role=7), {"plugin": "no-role"}, waiting))
    assert helper.list_repos() == [ready, waiting]
    repos_file(_doc())
    assert helper.list_repos() == []


# -- cloned, read from disk ----------------------------------------------------


@pytest.fixture
def installed(tmp_path: Path):
    """The helper copied into an agent folder of its own: ``(module, folder)``."""
    folder = tmp_path / "agent"
    (folder / "scripts").mkdir(parents=True)
    script = folder / "scripts" / "cinna_repos.py"
    script.write_bytes(SCRIPT.read_bytes())
    spec = importlib.util.spec_from_file_location("cinna_repos_installed", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, folder.resolve()


def _cloned(module) -> list[Any]:
    listed = [entry["cloned"] for entry in module.list_repos()]
    assert [module.require_repo("specs")["cloned"]] == listed
    return listed


@pytest.mark.parametrize("git_is_a_file", [False, True], ids=["directory", "file"])
def test_a_clone_made_after_the_file_was_written_is_seen(
    installed, repos_file, monkeypatch, tmp_path: Path, git_is_a_file
) -> None:
    module, folder = installed
    repos_file(_doc(_entry(cloned=False)))
    # The agent folder comes from the script, not from where it is run.
    monkeypatch.chdir(tmp_path)
    assert _cloned(module) == [False]
    clone = folder / "app-data" / "repos" / "Example__Specs"
    clone.mkdir(parents=True)
    assert _cloned(module) == [False]
    if git_is_a_file:
        (clone / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    else:
        (clone / ".git").mkdir()
    assert _cloned(module) == [True]


def test_a_clone_that_is_gone_is_not_cloned(installed, repos_file) -> None:
    module, _ = installed
    repos_file(_doc(_entry(cloned=True)))
    assert _cloned(module) == [False]


def test_a_null_path_is_not_cloned(installed, repos_file) -> None:
    module, _ = installed
    repos_file(_doc(_entry(path=None, cloned=True)))
    assert _cloned(module) == [False]


@pytest.mark.parametrize("kind", ["absolute", "parent", "inner_parent", "backslash", "drive"])
def test_a_path_outside_the_agent_folder_keeps_the_files_value(
    installed, repos_file, kind
) -> None:
    module, folder = installed
    outside = folder.parent / "elsewhere"
    (outside / ".git").mkdir(parents=True)
    path = {
        "absolute": str(outside),
        "parent": "../elsewhere",
        "inner_parent": "scripts/../../elsewhere",
        "backslash": "..\\elsewhere",
        "drive": "C:\\elsewhere",
    }[kind]
    for value in (False, True):
        repos_file(_doc(_entry(path=path, cloned=value)))
        assert _cloned(module) == [value]


def test_the_guide_gives_the_helpers_setup_sentences(helper) -> None:
    guide = SCRIPT.parents[3] / "guides" / "15-github-repos.md"
    text = guide.read_text(encoding="utf-8")
    for status in ("needs_choice", "needs_sign_in", "needs_reconnect", "needs_access"):
        assert f"`{helper._MESSAGES[status].format(role='<role>')}`" in text


# -- command line --------------------------------------------------------------


def _run(*args: str, repos_file: Path | None = None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != ENV}
    if repos_file is not None:
        env[ENV] = str(repos_file)
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, timeout=60, check=False, env=env,
    )


def test_the_command_prints_json_and_exits_zero(repos_file) -> None:
    entry, waiting = _entry(), _entry(plugin="spec-writer@team-plugins", status="needs_access")
    path = repos_file(_doc(entry, waiting))

    result = _run("require", "specs", "--plugin", "code-review", repos_file=path)
    assert (result.returncode, result.stderr) == (0, "")
    assert json.loads(result.stdout) == entry

    result = _run("list", repos_file=path)
    assert result.returncode == 0
    assert json.loads(result.stdout) == [entry, waiting]


def test_a_refusal_puts_only_the_sentence_on_stderr_and_exits_one(repos_file) -> None:
    path = repos_file(_doc(_entry(status="needs_sign_in")))
    result = _run("require", "specs", repos_file=path)
    assert (result.returncode, result.stdout, result.stderr) == (1, "", NOT_CONNECTED + "\n")


@pytest.mark.parametrize("args", [("list",), ("require", "specs")])
def test_outside_cinna_the_command_exits_three(args) -> None:
    result = _run(*args)
    assert (result.returncode, result.stdout, result.stderr) == (3, "", NOT_IN_CINNA + "\n")
