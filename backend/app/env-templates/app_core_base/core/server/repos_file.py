"""
Tell the agent's scripts which repositories its plugins need (``CINNA_REPOS_FILE``).

The backend sends them with every chat message (``session_state["plugin_repos"]``);
``apply`` writes them, before the engine starts, to the file ``scripts/cinna_repos.py``
of the agent kit reads::

    {"schema": 1, "repositories": [{"plugin", "role", "url", "owner", "name",
                                    "access", "path", "cloned", "status"}]}

and writes whose commits the agent makes to the file ``/etc/gitconfig`` includes
(github_access.py). A ``/run:`` command sees what the last message left.
"""

import json
import logging
import os
from pathlib import Path
from typing import Any

from . import github_access

logger = logging.getLogger(__name__)

# Not a secret-like name: an engine's own env filter must let it through.
REPOS_FILE_ENV = "CINNA_REPOS_FILE"
REPOS_SCHEMA = 1

HELPER_SOURCE = github_access.CORE_DIR / "scripts" / "cinna_repos.py"


def apply(payload: Any, workspace: Path) -> bool:
    """Write what a message says about repositories. Blocking.

    True when ``CINNA_REPOS_FILE`` was set or removed, so engines that are
    already running have the wrong environment.
    """
    if not isinstance(payload, dict):
        return False  # A backend that doesn't know of them.
    if not payload.get("enabled"):
        _remove(github_access.REPOS_FILE)
        _remove(github_access.GIT_IDENTITY_FILE)
        return os.environ.pop(REPOS_FILE_ENV, None) is not None

    repositories = [
        {**entry, "cloned": _is_cloned(workspace, entry.get("path"))}
        for entry in payload.get("repositories") or []
    ]
    _write(
        github_access.REPOS_FILE,
        json.dumps({"schema": REPOS_SCHEMA, "repositories": repositories}, indent=2),
    )
    _write_git_identity(payload.get("git_identity"))
    if repositories:
        _install_helper(workspace)
    location = str(github_access.REPOS_FILE)
    if os.environ.get(REPOS_FILE_ENV) == location:
        return False
    os.environ[REPOS_FILE_ENV] = location
    return True


def _is_cloned(workspace: Path, path: Any) -> bool:
    return isinstance(path, str) and (workspace / path / ".git").exists()


def _write(path: Path, text: str) -> None:
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        github_access.write_atomically(path, text, 0o600)
    except OSError:
        # Better none than the last run's, which may name somebody's repositories.
        _remove(path)
        raise


def _remove(path: Path) -> None:
    path.unlink(missing_ok=True)


def _write_git_identity(identity: Any) -> None:
    if not isinstance(identity, dict):
        _remove(github_access.GIT_IDENTITY_FILE)
        return
    _write(
        github_access.GIT_IDENTITY_FILE,
        f"[user]\n\tname = {_quoted(identity['name'])}\n"
        f"\temail = {_quoted(identity['email'])}\n",
    )


def _quoted(value: str) -> str:
    """A git config value that means exactly ``value``, on one line."""
    line = "".join(char if char.isprintable() else " " for char in value)
    return '"' + line.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _install_helper(workspace: Path) -> None:
    """Give the agent the kit's helper, unless it has a file of that name."""
    target = workspace / "scripts" / HELPER_SOURCE.name
    try:
        target.parent.mkdir(exist_ok=True)
        with open(target, "xb") as file:
            file.write(HELPER_SOURCE.read_bytes())
    except FileExistsError:
        pass
    except OSError as exc:
        logger.warning("Could not add %s: %s", target, exc)
