#!/usr/bin/env python3
"""The repositories this agent's plugins need, by role.

Usage: uv run scripts/cinna_repos.py {list | require ROLE [--plugin PLUGIN]}

A plugin names the repositories it works with by role. Cinna writes which
repository fills each role, and whether it can be used now, to the JSON file named
by ``CINNA_REPOS_FILE``. This helper reads it::

    from cinna_repos import RepoError, require_repo
    repo = require_repo("specs")
    repo["path"]      # where its clone goes, relative to the agent folder

or on the command line, printing JSON::

    uv run scripts/cinna_repos.py require specs

``cloned`` is checked on disk at each call: true when ``<path>/.git`` exists in the
agent folder.

A repository that can't be used yet raises :class:`RepoError`, whose text is a
sentence for the user: relay it word for word. Exit codes: 0 ok, 1 not usable (the
sentence is on stderr), 3 Cinna provides no repositories here, so the plugin's own
instructions apply. Guide 15 of the kit.

Standard library only. Python 3.10+.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path, PureWindowsPath

HELPER_VERSION = "1.40.0"
REPOS_FILE_ENV = "CINNA_REPOS_FILE"
REPOS_SCHEMA = 1

_USABLE = ("ready", "unknown")
_THEN = "Finish setup by the message box, then say continue."
_NEEDS_SIGN_IN = "The {role} repository isn't connected yet. " + _THEN
_MESSAGES = {
    "needs_choice": "The {role} repository hasn't been chosen yet. " + _THEN,
    "needs_sign_in": _NEEDS_SIGN_IN,
    "needs_reconnect": "The sign-in for the {role} repository has expired. " + _THEN,
    "needs_access": "Cinna doesn't have access to the {role} repository yet. " + _THEN,
    "unsupported_host": (
        "The {role} repository is on a host Cinna can't connect to yet. "
        "Only GitHub repositories work for now."
    ),
}


class RepoError(RuntimeError):
    """A repository can't be used. ``str(exc)`` is written for a person: relay it.

    ``code`` is ``needs_choice``, ``needs_sign_in``, ``needs_reconnect``,
    ``needs_access``, ``unsupported_host``, ``not_ready``, ``unknown_role``,
    ``ambiguous_role``, ``not_in_cinna``, ``repos_file_unreadable`` or
    ``repos_file_unsupported``. ``role`` is None when no role is involved.
    """

    def __init__(self, code: str, message: str, role: str | None = None):
        super().__init__(message)
        self.code = code
        self.role = role


def _unreadable() -> RepoError:
    return RepoError(
        "repos_file_unreadable",
        "Cinna's repository list couldn't be read. Say continue to try again.",
    )


def _with_current_clone(entry: dict) -> dict:
    """`entry` with ``cloned`` read from disk.

    Cinna writes the file once, before the turn, so its ``cloned`` is stale as soon
    as the agent clones. A path that could leave the agent folder is not looked at.
    """
    path = entry.get("path")
    if path is None:
        return entry | {"cloned": False}
    if not isinstance(path, str) or not path:
        return entry
    # The Windows flavour reads both separators, and any root or drive as an anchor.
    parsed = PureWindowsPath(path)
    if parsed.anchor or ".." in parsed.parts:
        return entry
    agent_folder = Path(__file__).resolve().parents[1]
    # `os.path.exists` never raises. `.git` is a file in a worktree or submodule.
    return entry | {"cloned": os.path.exists(agent_folder / path / ".git")}


def list_repos() -> list[dict]:
    """Every repository the agent's plugins declare, whatever its status."""
    location = os.environ.get(REPOS_FILE_ENV)
    if not location:
        raise RepoError(
            "not_in_cinna",
            "Cinna doesn't provide repositories here, so the plugin's own instructions apply.",
        )
    try:
        data = json.loads(Path(location).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        raise _unreadable() from None
    if not isinstance(data, dict):
        raise _unreadable()
    schema = data.get("schema")
    # `type`, not `==`: JSON `true` and `1.0` equal 1 in Python.
    if type(schema) is not int or schema != REPOS_SCHEMA:
        raise RepoError(
            "repos_file_unsupported",
            "Cinna's repository list is newer than this agent's helper. "
            "Update the agent's scripts/cinna_repos.py from the kit.",
        )
    entries = data.get("repositories")
    if not isinstance(entries, list):
        raise _unreadable()
    return [
        _with_current_clone(e)
        for e in entries
        if isinstance(e, dict) and isinstance(e.get("role"), str)
    ]


def _is_from(entry: dict, plugin: str) -> bool:
    """Whether `entry` belongs to `plugin`, given as ``name`` or ``name@marketplace``."""
    full_name = entry.get("plugin")
    if not isinstance(full_name, str):
        return False
    return plugin in (full_name, full_name.partition("@")[0])


def require_repo(role: str, plugin: str | None = None) -> dict:
    """The one repository with this role, usable now. Raises :class:`RepoError`.

    ``plugin`` (``name`` or ``name@marketplace``) picks one when several of the
    agent's plugins declare the same role.
    """
    matches = [
        entry
        for entry in list_repos()
        if entry["role"] == role and (plugin is None or _is_from(entry, plugin))
    ]
    if not matches:
        raise RepoError(
            "unknown_role", f"No plugin of this agent declares a repository named '{role}'.", role
        )
    if len(matches) > 1:
        plugins = ", ".join(str(entry.get("plugin")) for entry in matches)
        raise RepoError(
            "ambiguous_role",
            f"Several plugins of this agent declare a repository named '{role}' ({plugins}). "
            "Name the plugin as well.",
            role,
        )
    entry = matches[0]
    status = entry.get("status")
    if not entry.get("url"):
        status = "needs_choice"
    elif status in _USABLE:
        return entry
    if isinstance(status, str) and status in _MESSAGES:
        raise RepoError(status, _MESSAGES[status].format(role=role), role)
    # A status this helper doesn't know: the usual remedy, under its own code.
    raise RepoError("not_ready", _NEEDS_SIGN_IN.format(role=role), role)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="The repositories this agent's plugins need.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="Print every declared repository, usable or not.")
    require = commands.add_parser("require", help="Print one repository that is usable now.")
    require.add_argument("role", help="The role the plugin names the repository by.")
    require.add_argument("--plugin", help="The plugin, when several declare the same role.")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        result = list_repos() if args.command == "list" else require_repo(args.role, args.plugin)
    except RepoError as err:
        print(err, file=sys.stderr)
        return 3 if err.code == "not_in_cinna" else 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
