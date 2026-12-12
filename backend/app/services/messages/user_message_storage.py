"""Where the files of user messages live on disk.

Layout under ``settings.USER_MESSAGE_STORAGE_DIR``::

    <message_id>/<relative paths>     a message's files (only if it has any)
    .drafts/<draft_id>/<paths>        a draft's files, until it is decided
    .tmp/<uuid>/                      ingest scratch

Scratch is on the same filesystem, so promoting it is one atomic rename, and a
draft's files become a message's by hard links (no second copy).
"""
import os
import shutil
import time
import uuid
from pathlib import Path

from app.core.config import settings
from app.services.common.data_dirs import remove_data_subdir

TMP_DIRNAME = ".tmp"
DRAFTS_DIRNAME = ".drafts"
STALE_SECONDS = 60 * 60


def _file_in(folder: Path, path: str) -> Path | None:
    """``folder/path`` on disk; None if missing, a symlink or outside ``folder``."""
    target = folder / path
    resolved = target.resolve()
    # The root itself may sit behind a symlink; nothing below it may.
    real_folder = folder.parent.resolve() / folder.name
    expected = real_folder / path
    if resolved != expected or not resolved.is_relative_to(real_folder):
        return None
    return resolved if resolved.is_file() else None


def _uuid_names(names: list[str]) -> list[uuid.UUID]:
    ids = []
    for name in names:
        try:
            value = uuid.UUID(name)
        except ValueError:
            continue
        if str(value) == name:
            ids.append(value)
    return ids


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
        return _file_in(cls.message_dir(message_id), path)

    # ── Drafts ─────────────────────────────────────────────────────

    @classmethod
    def drafts_root(cls) -> Path:
        return cls.root() / DRAFTS_DIRNAME

    @classmethod
    def draft_dir(cls, draft_id: uuid.UUID) -> Path:
        return cls.drafts_root() / str(draft_id)

    @classmethod
    def promote_draft(cls, tmp: Path, draft_id: uuid.UUID) -> None:
        """Move an ingested scratch tree into place as the draft's folder."""
        cls.drafts_root().mkdir(parents=True, exist_ok=True, mode=0o755)
        target = cls.draft_dir(draft_id)
        if target.exists():
            raise FileExistsError(str(target))
        os.rename(tmp, target)

    @classmethod
    def remove_draft(cls, draft_id: uuid.UUID) -> bool:
        return remove_data_subdir(cls.drafts_root(), str(draft_id), what="user message draft")

    @classmethod
    def draft_file_path(cls, draft_id: uuid.UUID, path: str) -> Path | None:
        """A draft's file on disk; None if missing, a symlink or outside its folder."""
        return _file_in(cls.draft_dir(draft_id), path)

    @classmethod
    def link_draft_to_tmp(cls, draft_id: uuid.UUID, paths: list[str]) -> Path:
        """A fresh scratch folder holding hard links to these draft files.

        ``promote`` then renames it into place as a message's folder, and the
        draft's own folder stays untouched until the send has committed. A
        filesystem without hard links gets copies.
        """
        tmp = cls.tmp_dir()
        try:
            for path in paths:
                source = cls.draft_file_path(draft_id, path)
                if source is None:
                    raise FileNotFoundError(f"Draft file missing: {path}")
                target = tmp / path
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
                try:
                    os.link(source, target)
                except OSError:
                    shutil.copy2(source, target)
        except BaseException:
            cls.discard_tmp(tmp)
            raise
        return tmp

    @classmethod
    def stale_draft_dirs(cls, max_age_seconds: int = STALE_SECONDS) -> list[uuid.UUID]:
        """Ids of the draft folders older than that."""
        return _uuid_names(_stale_dirs(cls.drafts_root(), max_age_seconds))

    @classmethod
    def sweep_stale_tmp(cls, max_age_seconds: int = STALE_SECONDS) -> int:
        """Remove scratch a crashed ingest left; returns how many folders."""
        return sum(
            remove_data_subdir(cls.tmp_root(), name, what="user message scratch")
            for name in _stale_dirs(cls.tmp_root(), max_age_seconds)
        )

    @classmethod
    def stale_message_dirs(cls, max_age_seconds: int = STALE_SECONDS) -> list[uuid.UUID]:
        """Ids of the message folders older than that (``.tmp`` and ``.drafts`` are not ids)."""
        return _uuid_names(_stale_dirs(cls.root(), max_age_seconds))
