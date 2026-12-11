"""
Set ``gh`` and ``git`` up for an agent whose plugins need GitHub repositories.

The plugin manifest says whether they do (``github``). If so, ``apply`` makes

- the link ``/usr/local/bin/gh`` to Cinna's wrapper (``core/bin/gh``). Both a
  login shell and the engines have that directory on ``PATH``;
- a section in ``/etc/gitconfig``: the github.com credential helper, and whose
  commits they are. System scope, so a repository's or the user's own settings
  win.

Otherwise it removes what it made, and the agent is as it would be without it.
None of it is a security boundary: the agent can bypass it all. What an agent
gets is decided by the backend, per request.
"""

import logging
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Literal

logger = logging.getLogger(__name__)

CORE_DIR = Path(__file__).resolve().parents[1]
WRAPPER = CORE_DIR / "bin" / "gh"
CREDENTIAL_HELPER = CORE_DIR / "bin" / "git-credential-cinna"
# The real gh, from the image; not on PATH. Also in ../github_cli.py.
BUNDLED_GH = Path("/usr/local/lib/cinna/gh")

GH_LINK = Path("/usr/local/bin/gh")
SYSTEM_GITCONFIG = Path("/etc/gitconfig")

# What a turn is told (repos_file.py): outside the workspace, so it overwrites no
# file of the user's and is never published.
RUN_DIR = Path("/run/cinna")
REPOS_FILE = RUN_DIR / "repos.json"
GIT_IDENTITY_FILE = RUN_DIR / "git-identity"

GhWrapper = Literal["linked", "kept_existing", "off"]

_BEGIN = "# >>> cinna-github (written by Cinna; changes here are lost)"
_END = "# <<< cinna-github"
_SECTION_RE = re.compile(
    rf"^{re.escape(_BEGIN)}$.*?^{re.escape(_END)}$\n?", re.MULTILINE | re.DOTALL
)
_GITHUB_REMOTES = (
    "https://github.com/**",
    "git@github.com:*/**",
    "ssh://git@github.com/**",
)

_wanted = False


def apply(wanted: bool) -> None:
    """Make ``gh`` and ``git`` use Cinna's GitHub access, or stop. Never raises.

    Blocking (runs ``git``); call it off the event loop.
    """
    global _wanted
    _wanted = wanted
    for step in (_apply_link, _apply_gitconfig):
        try:
            step(wanted)
        except (OSError, ValueError) as exc:
            logger.warning("GitHub setup: %s failed: %s", step.__name__, exc)


def gh_wrapper() -> GhWrapper:
    """What ``gh`` is in this container, for ``GET /runtime/manifest``."""
    if _link_is_ours():
        return "linked"
    return "kept_existing" if _wanted and os.path.lexists(GH_LINK) else "off"


def write_atomically(path: Path, text: str, mode: int) -> None:
    """Replace ``path`` in one step, so no reader sees half of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(text)
        os.chmod(temp, mode)
        os.replace(temp, path)
    except BaseException:
        os.unlink(temp)
        raise


# ── gh ──────────────────────────────────────────────────────────────────────


def _link_is_ours() -> bool:
    try:
        return os.readlink(GH_LINK) == str(WRAPPER)
    except OSError:
        return False


def _apply_link(wanted: bool) -> None:
    if _link_is_ours():
        if not wanted:
            GH_LINK.unlink()
        return
    if not wanted:
        return
    if not os.access(BUNDLED_GH, os.X_OK):
        # An image from before gh was in it: "command not found", as ever.
        logger.warning("GitHub setup: no gh in this image")
        return
    if os.path.lexists(GH_LINK):
        logger.warning("GitHub setup: %s is not Cinna's, left alone", GH_LINK)
        return
    GH_LINK.symlink_to(WRAPPER)


# ── git ─────────────────────────────────────────────────────────────────────


def _apply_gitconfig(wanted: bool) -> None:
    try:
        before = SYSTEM_GITCONFIG.read_text(encoding="utf-8")
    except FileNotFoundError:
        before = ""
    after = _SECTION_RE.sub("", before)
    if wanted and not _user_has_git_helper():
        if after and not after.endswith("\n"):
            after += "\n"
        after += _gitconfig_section()
    if after == before:
        return
    if after:
        write_atomically(SYSTEM_GITCONFIG, after, 0o644)
    else:
        SYSTEM_GITCONFIG.unlink()


def _user_has_git_helper() -> bool:
    """Whether the user's own git config has a credential helper for github.com.

    ``useHttpPath`` would stop their stored logins from matching.
    """
    try:
        completed = subprocess.run(
            ["git", "config", "--global", "--get-urlmatch", "credential.helper"]
            + ["https://github.com"],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _gitconfig_section() -> str:
    lines = [
        _BEGIN,
        '[credential "https://github.com"]',
        f"\thelper = {CREDENTIAL_HELPER}",
        "\tuseHttpPath = true",
    ]
    for pattern in _GITHUB_REMOTES:
        lines += [
            f'[includeIf "hasconfig:remote.*.url:{pattern}"]',
            f"\tpath = {GIT_IDENTITY_FILE}",
        ]
    return "\n".join([*lines, _END]) + "\n"
