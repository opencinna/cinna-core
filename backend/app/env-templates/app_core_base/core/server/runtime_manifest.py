"""
Runtime manifest: what this environment's image ships and what actually runs.

Two sources, both read once per process:

- the image manifest written at build time (``/etc/cinna/image-manifest.json``,
  see the ``cinna-manifest`` block of each template Dockerfile). Absent on
  images built before versioning (pre-2.0.0) — then ``manifest`` is ``None``.
- live versions: ``opencode --version``, ``claude --version`` and the installed
  ``claude-agent-sdk`` distribution. A binary that is missing or does not
  answer gives ``None`` for its key; nothing is ever invented.
- the env-core version: the one-line ``core/VERSION`` file shipped with this
  core (``live["env_core"]``; ``None`` when the file is missing).

``GET /runtime/manifest`` (routes.py) returns :func:`get_runtime_manifest`; the
adapters read engine and image versions from here for the per-turn usage
metadata (``adapters/usage_metadata.py``).
"""

import json
import logging
import os
import re
import subprocess
import threading
from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import Optional

from . import github_access

logger = logging.getLogger(__name__)

IMAGE_MANIFEST_PATH = Path(
    os.getenv("CINNA_IMAGE_MANIFEST_PATH", "/etc/cinna/image-manifest.json")
)

# A version command that hangs must not hold the route (or a turn) for long.
# Both commands together stay under the backend's 10 s read of
# ``GET /runtime/manifest`` (docker_adapter.get_runtime_manifest); each answers
# in well under a second on 2.0.0 images and neither starts a daemon (probed).
VERSION_COMMAND_TIMEOUT_S = 4

CORE_VERSION_PATH = Path(__file__).resolve().parents[1] / "VERSION"

_VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:[-+.][0-9A-Za-z.\-+]*)?")

_lock = threading.Lock()
_manifest_loaded = False
_manifest: Optional[dict] = None
_live: Optional[dict] = None


def parse_version(text: Optional[str]) -> Optional[str]:
    """First ``X.Y.Z`` in a ``--version`` output (``opencode v2.2.5`` → ``2.2.5``,
    ``2.1.318 (Claude Code)`` → ``2.1.318``); ``None`` when there is none."""
    if not text:
        return None
    match = _VERSION_RE.search(text)
    return match.group(0) if match else None


def _command_version(argv: list[str]) -> Optional[str]:
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=VERSION_COMMAND_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.info("Version probe %s failed: %s", argv[0], exc)
        return None
    if completed.returncode != 0:
        logger.info("Version probe %s exited %s", argv[0], completed.returncode)
        return None
    return parse_version(completed.stdout) or parse_version(completed.stderr)


def _distribution_version(name: str) -> Optional[str]:
    try:
        return importlib_metadata.version(name)
    except importlib_metadata.PackageNotFoundError:
        return None


def read_image_manifest() -> Optional[dict]:
    """The build-time image manifest, or ``None`` (missing or unreadable)."""
    global _manifest_loaded, _manifest
    with _lock:
        if _manifest_loaded:
            return _manifest
        try:
            data = json.loads(IMAGE_MANIFEST_PATH.read_text(encoding="utf-8"))
            _manifest = data if isinstance(data, dict) else None
        except FileNotFoundError:
            _manifest = None
        except (OSError, ValueError) as exc:
            logger.warning("Could not read %s: %s", IMAGE_MANIFEST_PATH, exc)
            _manifest = None
        _manifest_loaded = True
        return _manifest


def core_version() -> Optional[str]:
    """This env-core's version (``core/VERSION``, stripped), or ``None``."""
    try:
        value = CORE_VERSION_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def live_versions() -> dict:
    """Versions of what is installed and runs, cached for the process lifetime.

    Blocking (runs two short subprocesses on the first call); call it off the
    event loop.
    """
    global _live
    with _lock:
        if _live is not None:
            return dict(_live)
    live = {
        "opencode": _command_version(["opencode", "--version"]),
        "claude_code_cli": _command_version(["claude", "--version"]),
        "claude_agent_sdk": _distribution_version("claude-agent-sdk"),
        "env_core": core_version(),
    }
    with _lock:
        if _live is None:
            _live = live
        return dict(_live)


def get_runtime_manifest() -> dict:
    """``{"manifest": <file JSON or null>, "live": {...}, "gh_wrapper": "linked" |
    "kept_existing" | "off"}`` (blocking; versions cached)."""
    return {
        "manifest": read_image_manifest(),
        "live": live_versions(),
        "gh_wrapper": github_access.gh_wrapper(),
    }


def image_version() -> Optional[str]:
    """``image_version`` from the image manifest, ``None`` before versioning."""
    manifest = read_image_manifest() or {}
    value = manifest.get("image_version")
    return value if isinstance(value, str) and value else None


def manifest_value(key: str) -> Optional[str]:
    """A string value from the image manifest (e.g. ``"opencode"``), or ``None``.

    Never runs a subprocess, so it is safe on the event loop.
    """
    manifest = read_image_manifest() or {}
    value = manifest.get(key)
    return value if isinstance(value, str) and value else None


def reset_cache_for_tests() -> None:
    """Forget cached values (unit tests only)."""
    global _manifest_loaded, _manifest, _live
    with _lock:
        _manifest_loaded = False
        _manifest = None
        _live = None
