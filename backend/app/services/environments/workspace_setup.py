"""Workspace setup inputs: names, fingerprint and output trimming (pure, no DB).

An agent's workspace declares what its container needs beyond the template
image through three top-level files, applied in this order on every new
container and whenever their content changes:

1. ``workspace_system_packages.txt`` (apt packages)
2. ``workspace_requirements.txt`` (pip packages, installed with ``uv``)
3. ``agent_env_setup.sh`` (free-form setup script, run as root)

The lifecycle compares a fingerprint of the three files with a marker file
stored inside the container. The marker dies with the container, so a
recreated container always runs setup; an unchanged fingerprint costs one exec.
"""

import hashlib
import os
import stat
from pathlib import Path

WORKSPACE_REQUIREMENTS_FILE = "workspace_requirements.txt"
WORKSPACE_SYSTEM_PACKAGES_FILE = "workspace_system_packages.txt"
AGENT_ENV_SETUP_SCRIPT = "agent_env_setup.sh"

# Step order: apt, then pip, then the script.
SETUP_INPUT_FILES: tuple[str, ...] = (
    WORKSPACE_SYSTEM_PACKAGES_FILE,
    WORKSPACE_REQUIREMENTS_FILE,
    AGENT_ENV_SETUP_SCRIPT,
)

# Bump whenever the install commands change meaning, so every container
# re-runs setup once.
SETUP_PROTOCOL_VERSION = "1"

# Inside the container: 64 lowercase hex chars, no newline.
SETUP_MARKER_PATH = "/var/lib/cinna/workspace_setup.fingerprint"

# Relative to the workspace root; written inside the container only.
SETUP_LOG_REL = "logs/agent_env_setup.log"

# The two values the script sees in CINNA_SETUP_REASON.
SETUP_REASON_NEW_CONTAINER = "new_container"
SETUP_REASON_FILES_CHANGED = "files_changed"
SETUP_REASONS: tuple[str, ...] = (SETUP_REASON_NEW_CONTAINER, SETUP_REASON_FILES_CHANGED)

# Last bytes of a step's output kept in errors and action-log details.
OUTPUT_TAIL_BYTES = 65536

_READ_CHUNK_BYTES = 65536


def _open_setup_input(workspace_dir: Path, name: str) -> int | None:
    """Open a top-level workspace setup input read-only; None when it counts as absent.

    This is the single "present" predicate for the setup inputs (fingerprint,
    install list reads, script gate). The workspace is agent-controlled, so the
    file must be a regular file that sits directly in the workspace: a symlink
    (at any point), a path resolving outside the workspace, a directory or a
    FIFO all count as absent. Opened with ``O_NOFOLLOW | O_NONBLOCK`` and
    re-checked with ``fstat`` so a swap between the check and the open cannot
    redirect the read. The caller owns the returned fd.
    """
    candidate = workspace_dir / name
    try:
        if candidate.is_symlink():
            return None
        root = workspace_dir.resolve()
        resolved = candidate.resolve()
        if resolved.parent != root or not resolved.is_file():
            return None
        fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            return fd
    except OSError:
        pass
    os.close(fd)
    return None


def _hash_input_file(workspace_dir: Path, name: str) -> str | None:
    """sha256 hex of a setup input file, or None when it counts as absent."""
    fd = _open_setup_input(workspace_dir, name)
    if fd is None:
        return None
    try:
        digest = hashlib.sha256()
        with os.fdopen(fd, "rb") as handle:
            fd = -1  # owned by the file object now
            while chunk := handle.read(_READ_CHUNK_BYTES):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def setup_input_present(workspace_dir: Path, name: str) -> bool:
    """Whether a setup input file exists under the same rules as the fingerprint."""
    fd = _open_setup_input(workspace_dir, name)
    if fd is None:
        return False
    os.close(fd)
    return True


def read_setup_input(workspace_dir: Path, name: str, *, max_bytes: int) -> bytes | None:
    """Bytes of a setup input file, or None when it counts as absent.

    Same presence rules as the fingerprint. Raises ``ValueError`` when the file
    is larger than ``max_bytes`` (checked before reading).
    """
    fd = _open_setup_input(workspace_dir, name)
    if fd is None:
        return None
    with os.fdopen(fd, "rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        if size > max_bytes:
            raise ValueError(f"{name} is too large ({size} bytes, limit {max_bytes} bytes)")
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:  # grew after the size check
        raise ValueError(f"{name} is too large (over {max_bytes} bytes)")
    return data


def compute_setup_fingerprint(workspace_dir: Path) -> str:
    """Composite sha256 over the setup input files' bytes and the protocol version.

    Byte-exact (no normalisation): any edit, including whitespace or a comment,
    changes the fingerprint. A file that is absent (or unsafe to read, see
    ``_hash_input_file``) contributes ``absent``.
    """
    composite = hashlib.sha256()
    composite.update(f"cinna-setup:{SETUP_PROTOCOL_VERSION}\n".encode())
    for name in SETUP_INPUT_FILES:
        file_hash = _hash_input_file(workspace_dir, name) or "absent"
        composite.update(f"{name}\0{file_hash}\n".encode())
    return composite.hexdigest()


def tail_output(text: str, *, script: bool = False) -> str:
    """Return the last ``OUTPUT_TAIL_BYTES`` bytes of ``text``, marked when truncated.

    ``script=True`` points the reader at the full log file, which only exists
    for the setup script step.
    """
    data = text.encode("utf-8", errors="replace")
    if len(data) <= OUTPUT_TAIL_BYTES:
        return text
    prefix = (
        f"[… output truncated, full log in {SETUP_LOG_REL}]\n" if script else "[… truncated]\n"
    )
    return prefix + data[-OUTPUT_TAIL_BYTES:].decode("utf-8", errors="ignore")
