"""Where the files of user messages live on disk.

Layout under ``settings.USER_MESSAGE_STORAGE_DIR``::

    <message_id>/<relative paths>     a message's files (only if it has any)
    .tmp/<uuid>/                      ingest scratch

Scratch is on the same filesystem, so promoting it is one atomic rename.
"""
import os
import shutil
import time
import uuid
from pathlib import Path

from app.core.config import settings
from app.services.common.data_dirs import remove_data_subdir

TMP_DIRNAME = ".tmp"
STALE_SECONDS = 60 * 60


def _stale_dirs(root: Path, max_age_seconds: int) -> list[str]:
    """Names of the folders (not symlinks) in ``root`` older than that."""
    if not root.is_dir():
        return []
    cutoff = time.time() - max_age_seconds
    names = []
    for entry in root.iterdir():
        try:
            if (
                not entry.is_symlink()
                and entry.is_dir()
                and entry.stat().st_mtime < cutoff
            ):
                names.append(entry.name)
        except OSError:
            continue
    return names


class UserMessageStorage:
    @staticmethod
    def root() -> Path:
        return Path(settings.USER_MESSAGE_STORAGE_DIR)

    @classmethod
    def message_dir(cls, message_id: uuid.UUID) -> Path:
        return cls.root() / str(message_id)

    @classmethod
    def tmp_root(cls) -> Path:
        return cls.root() / TMP_DIRNAME

    @classmethod
    def tmp_dir(cls) -> Path:
        """Create and return a fresh scratch folder."""
        path = cls.tmp_root() / uuid.uuid4().hex
        path.mkdir(parents=True, mode=0o755)
        return path

    @staticmethod
    def discard_tmp(tmp: Path | None) -> None:
        """Remove a scratch folder; never raises."""
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)

    @classmethod
    def promote(cls, tmp: Path, message_id: uuid.UUID) -> None:
        """Move an ingested scratch tree into place as the message's folder."""
        target = cls.message_dir(message_id)
        if target.exists():
            raise FileExistsError(str(target))
        os.rename(tmp, target)

    @classmethod
    def remove_message(cls, message_id: uuid.UUID) -> bool:
        return remove_data_subdir(cls.root(), str(message_id), what="user message")

    @classmethod
    def file_path(cls, message_id: uuid.UUID, path: str) -> Path | None:
        """The file on disk; None if missing, a symlink or outside the message's folder."""
        folder = cls.message_dir(message_id)
        target = folder / path
        resolved = target.resolve()
        # The root itself may sit behind a symlink; nothing below it may.
        expected = folder.parent.resolve() / folder.name / path
        if resolved != expected or not resolved.is_relative_to(
            folder.parent.resolve() / folder.name
        ):
            return None
        return resolved if resolved.is_file() else None

    @classmethod
    def sweep_stale_tmp(cls, max_age_seconds: int = STALE_SECONDS) -> int:
        """Remove scratch a crashed ingest left; returns how many folders."""
        return sum(
            remove_data_subdir(cls.tmp_root(), name, what="user message scratch")
            for name in _stale_dirs(cls.tmp_root(), max_age_seconds)
        )

    @classmethod
    def stale_message_dirs(cls, max_age_seconds: int = STALE_SECONDS) -> list[uuid.UUID]:
        """Ids of the message folders older than that."""
        ids = []
        for name in _stale_dirs(cls.root(), max_age_seconds):
            try:
                message_id = uuid.UUID(name)
            except ValueError:
                continue
            if str(message_id) == name:
                ids.append(message_id)
        return ids
