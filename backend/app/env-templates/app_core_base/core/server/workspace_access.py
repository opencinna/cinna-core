"""
Scoped access to the workspace for the CLI: path check, exclude matcher, walk,
streaming zip and single-file upload.

Plain functions over a workspace root, without FastAPI. Every refusal is a
``WorkspaceAccessError``; ``routes.py`` turns it into ``{"detail": {...}}``.
"""

import errno
import io
import os
import posixpath
import stat
import threading
import time
import uuid
import zipfile
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

CREDENTIALS_DIR = "credentials"
# Mutagen never syncs names with this prefix, so half-written uploads use it.
MUTAGEN_TEMPORARY_PREFIX = ".mutagen-temporary-"

MAX_ENTRIES = 1000
MAX_DEPTH = 20
MAX_UPLOAD_BYTES = 100 * 1024 * 1024
MAX_EXCLUDE_PATTERNS = 200
MAX_EXCLUDE_PATTERN_LENGTH = 1024

_READ_CHUNK_BYTES = 1024 * 1024
# Small files are sent together: one thread-pool step per file would dominate
# the clone of a workspace with many of them.
_MIN_YIELD_BYTES = 64 * 1024

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class WorkspaceAccessError(Exception):
    """A refused request: HTTP status, machine-readable code, message, extras."""

    def __init__(self, status: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra

    @property
    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}


# ── Path check ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class WorkspacePath:
    """A checked path. All fields are symlink-free; ``rel`` of the root is ``""``."""

    root: str
    rel: str

    @property
    def abs(self) -> str:
        return os.path.join(self.root, self.rel) if self.rel else self.root


def _not_allowed(message: str) -> WorkspaceAccessError:
    return WorkspaceAccessError(403, "path_not_allowed", message)


def _invalid_path(message: str) -> WorkspaceAccessError:
    return WorkspaceAccessError(400, "invalid_path", message)


def _is_utf8(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _is_credentials(rel: str) -> bool:
    return rel.split("/", 1)[0].casefold() == CREDENTIALS_DIR


def _is_inside_credentials(root: str, rel: str) -> bool:
    """By file identity, for mounts where another name reaches the same folder."""
    try:
        credentials = os.stat(os.path.join(root, CREDENTIALS_DIR))
    except OSError:
        return False
    while rel:
        try:
            if os.path.samestat(os.stat(os.path.join(root, rel)), credentials):
                return True
        except OSError:
            pass  # does not exist (yet); an ancestor still can
        rel = posixpath.dirname(rel)
    return False


def resolve_path(root: str | os.PathLike[str], path: str) -> WorkspacePath:
    """Check a workspace-relative path and resolve its symlinks.

    The path does not have to exist. Refuses anything outside the workspace
    and anything in the root ``credentials/`` folder.
    """
    if "\0" in path or not _is_utf8(path):
        raise _invalid_path("The path is not valid")
    if path.startswith("/"):
        raise _not_allowed("The path must be relative to the workspace")
    parts = [part for part in path.split("/") if part not in ("", ".")]
    if ".." in parts:
        raise _not_allowed("The path must not contain '..'")

    real_root = os.path.realpath(root)
    real_path = os.path.realpath(os.path.join(real_root, *parts))
    if os.path.commonpath([real_root, real_path]) != real_root:
        raise _not_allowed("The path is outside the workspace")
    rel = os.path.relpath(real_path, real_root)
    rel = "" if rel == "." else rel
    if not _is_utf8(rel):
        raise _invalid_path("The path is not valid")

    if (
        _is_credentials("/".join(parts))
        or _is_credentials(rel)
        or _is_inside_credentials(real_root, rel)
    ):
        raise _not_allowed("The credentials folder is not accessible")
    return WorkspacePath(root=real_root, rel=rel)


def _stat_existing(path: WorkspacePath) -> os.stat_result:
    """``lstat`` of a file or folder that has to be there."""
    try:
        found = os.lstat(path.abs)
    except (FileNotFoundError, NotADirectoryError):
        raise WorkspaceAccessError(
            404, "path_not_found", f"Path not found: {path.rel}"
        ) from None
    except OSError:
        raise _invalid_path("The path is not valid") from None
    if not (stat.S_ISREG(found.st_mode) or stat.S_ISDIR(found.st_mode)):
        raise _invalid_path("The path is neither a file nor a folder")
    return found


# ── Exclude matcher ───────────────────────────────────────────────────────────


def _invalid_pattern(message: str) -> WorkspaceAccessError:
    return WorkspaceAccessError(400, "invalid_pattern", message)


def _glob_match(pattern: str, name: str) -> bool:
    """``doublestar.Match`` v4.7.1 (what Mutagen 0.18 uses) without ``[`` and ``{``.

    A port rather than a regular expression: the corner cases stay Mutagen's,
    and the bounded backtracking cannot explode on a hostile pattern.
    """
    pattern_length, name_length = len(pattern), len(name)
    p = n = 0
    # Where to resume after a mismatch: pattern and name position, per token.
    star_p = star_n = double_p = double_n = -1
    segment_start = True
    while n < name_length:
        if p < pattern_length:
            char = pattern[p]
            if char == "*":
                p += 1
                if pattern.startswith("*", p):
                    p += 1
                    if segment_start:
                        if p == pattern_length:
                            return True
                        if pattern[p] == "/":
                            p += 1
                            double_p, double_n = p, n
                            star_p = star_n = -1
                            continue
                segment_start = False
                star_p, star_n = p, n
                continue
            if char == "?":
                segment_start = False
                if name[n] != "/":
                    p += 1
                    n += 1
                    continue
            else:
                width = 1
                if char == "\\":
                    char = pattern[p + 1]
                    width = 2
                if char == name[n]:
                    p += width
                    n += 1
                    segment_start = char == "/"
                    continue

        if star_p >= 0 and name[star_n] != "/":
            star_n += 1
            p, n = star_p, star_n
            segment_start = False
            continue
        if double_p >= 0:
            slash = name.find("/", double_n)
            if slash >= 0:
                double_n = slash + 1
                p, n = double_p, double_n
                segment_start = True
                continue
        return False
    return pattern[p:] in ("", "*", "**", "/**", "**/", "/**/")


@dataclass(frozen=True)
class _ExcludePattern:
    glob: str
    literal: bool
    negated: bool
    directory_only: bool
    match_leaf: bool

    def matches(self, path: str, leaf: str, is_dir: bool) -> bool:
        if self.directory_only and not is_dir:
            return False
        if self.literal:
            return self.glob == path or (self.match_leaf and self.glob == leaf)
        return _glob_match(self.glob, path) or (
            self.match_leaf and _glob_match(self.glob, leaf)
        )


def _parse_pattern(raw: str) -> _ExcludePattern:
    if len(raw) > MAX_EXCLUDE_PATTERN_LENGTH:
        raise _invalid_pattern(
            f"A pattern is longer than {MAX_EXCLUDE_PATTERN_LENGTH} characters"
        )
    negated = raw.startswith("!")
    glob = raw[1:] if negated else raw
    if not glob or "\0" in glob:
        raise _invalid_pattern(f"Invalid exclude pattern: {raw!r}")

    # Mutagen cleans the pattern first ("./a//b" is "a/b") and keeps a trailing
    # slash. POSIX normpath would also keep a double leading slash; Go does not.
    anchored = glob.startswith("/")
    directory_only = len(glob) > 1 and glob.endswith("/")
    glob = posixpath.normpath("/" + glob.lstrip("/") if anchored else glob)
    glob = glob.removeprefix("/")
    if not glob:
        raise _invalid_pattern(f"The pattern {raw!r} targets the workspace root")

    i = 0
    while i < len(glob):
        if glob[i] == "\\":
            i += 1
            if i == len(glob):
                raise _invalid_pattern(f"The pattern {raw!r} ends in a lone backslash")
        elif glob[i] in "[{":
            raise _invalid_pattern(f"'{glob[i]}' is not supported in {raw!r}; escape it")
        i += 1

    return _ExcludePattern(
        glob=glob,
        literal=not any(char in glob for char in "*?\\"),
        negated=negated,
        directory_only=directory_only,
        match_leaf=not anchored and "/" not in glob,
    )


class ExcludeMatcher:
    """Mutagen's default ignore syntax, without ``[...]`` and ``{...}``.

    The last matching pattern wins and ``!`` re-includes. The walk does not
    enter an excluded folder, so nothing below it can be re-included.
    """

    def __init__(self, patterns: Sequence[str] = ()) -> None:
        if len(patterns) > MAX_EXCLUDE_PATTERNS:
            raise _invalid_pattern(f"More than {MAX_EXCLUDE_PATTERNS} exclude patterns")
        self._patterns = [_parse_pattern(raw) for raw in patterns]

    def excludes(self, path: str, is_dir: bool) -> bool:
        """Whether the workspace-relative ``path`` is excluded by its own match."""
        leaf = posixpath.basename(path)
        for pattern in reversed(self._patterns):
            if pattern.matches(path, leaf, is_dir):
                return not pattern.negated
        return False


# ── Walk ──────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Node:
    """A file or folder found by ``walk``; ``rel`` is workspace-relative."""

    rel: str
    is_dir: bool
    size: int
    mtime_us: int


def _node(rel: str, found: os.stat_result) -> Node:
    is_dir = stat.S_ISDIR(found.st_mode)
    return Node(rel, is_dir, 0 if is_dir else found.st_size, found.st_mtime_ns // 1000)


def _is_plain_folder(root: str, rel: str) -> bool:
    """No link anywhere in ``rel`` below the (already resolved) ``root``."""
    path = os.path.join(root, rel) if rel else root
    return os.path.realpath(path) == path


def walk(
    base: WorkspacePath,
    matcher: ExcludeMatcher,
    *,
    clone: bool = False,
    follow_file_links: bool = False,
) -> Iterator[Node]:
    """Yield everything below the folder ``base``, a folder before its contents.

    The patterns apply below ``base``, not to ``base`` itself: what the caller
    named explicitly is wanted. Links to folders are never entered.

    ``clone`` keeps the contents of the original workspace zip: no dot names,
    no ``__pycache__``, and ``credentials/`` included.
    """
    credentials_id = None
    if not clone:
        try:
            found_credentials = os.stat(os.path.join(base.root, CREDENTIALS_DIR))
            credentials_id = (found_credentials.st_dev, found_credentials.st_ino)
        except OSError:
            pass
    pending = [base.rel]
    while pending:
        folder = pending.pop()
        if not _is_plain_folder(base.root, folder):
            continue  # a link took the place of a folder, or a folder of its parent
        try:
            with os.scandir(os.path.join(base.root, folder)) as scan:
                children = sorted(scan, key=lambda entry: entry.name)
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            continue

        subfolders = []
        for child in children:
            name = child.name
            if name.startswith(MUTAGEN_TEMPORARY_PREFIX) or not _is_utf8(name):
                continue
            if clone and (name.startswith(".") or name == "__pycache__"):
                continue
            rel = f"{folder}/{name}" if folder else name
            if not clone and not folder and _is_credentials(name):
                continue
            try:
                is_link = child.is_symlink()
                if is_link and not follow_file_links:
                    continue
                found = child.stat(follow_symlinks=is_link)
            except (FileNotFoundError, NotADirectoryError, PermissionError):
                continue  # vanished, or a broken link
            except OSError as error:
                if error.errno == errno.ELOOP:
                    continue
                raise  # EIO and the like must not make a clone look complete
            is_dir = stat.S_ISDIR(found.st_mode)
            if is_dir and credentials_id == (found.st_dev, found.st_ino):
                continue  # another name for the root credentials folder
            if not (stat.S_ISREG(found.st_mode) or (is_dir and not is_link)):
                continue
            if matcher.excludes(rel, is_dir):
                continue
            if is_dir:
                subfolders.append(rel)
            yield _node(rel, found)
        pending.extend(reversed(subfolders))


# ── Streaming zip ─────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ZipSource:
    """A file to pack. ``max_size`` caps the read; ``None`` = its size when opened."""

    path: str
    name: str
    max_size: int | None = None
    follow_link: bool = False


class _Sink(io.RawIOBase):
    """Write-only, non-seekable buffer between ``ZipFile`` and the response."""

    def __init__(self) -> None:
        self._chunks: list[bytes] = []
        self.pending = 0

    def writable(self) -> bool:
        return True

    def write(self, data: Any) -> int:
        chunk = bytes(data)
        self._chunks.append(chunk)
        self.pending += len(chunk)
        return len(chunk)

    def take(self) -> bytes:
        data = b"".join(self._chunks)
        self._chunks.clear()
        self.pending = 0
        return data


def _open_regular(source: ZipSource) -> io.FileIO | None:
    """Open a file for reading; ``None`` when it is gone or no longer a file."""
    # A folder swapped for a link since the walk would lead outside the listing.
    if os.path.realpath(os.path.dirname(source.path)) != os.path.dirname(source.path):
        return None
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC
    if not source.follow_link:
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(source.path, flags)
    except PermissionError:
        raise
    except OSError:
        # Opening fails for other reasons too (EIO), and those must break the
        # transfer. Only a path that is no longer a regular file is skipped.
        try:
            found = os.stat(source.path, follow_symlinks=source.follow_link)
        except (FileNotFoundError, NotADirectoryError):
            return None
        if not stat.S_ISREG(found.st_mode):
            return None
        raise
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return None
    return io.FileIO(fd, "rb")


def _zip_info(name: str, found: os.stat_result) -> zipfile.ZipInfo:
    # UTC, not the container's local time: the CLI reads it as UTC.
    modified = time.gmtime(found.st_mtime)[:6]
    # The zip format holds 1980 to 2107.
    modified = min(max(modified, (1980, 1, 1, 0, 0, 0)), (2107, 12, 31, 23, 59, 58))
    info = zipfile.ZipInfo(name, date_time=modified)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = (found.st_mode & 0xFFFF) << 16
    return info


def stream_zip(sources: Iterable[ZipSource]) -> Iterator[bytes]:
    """Build a zip piece by piece, with nothing on disk and little in memory.

    Synchronous on purpose: ``StreamingResponse`` runs each step in the thread
    pool. A read error propagates, so the transfer breaks instead of looking
    complete.
    """
    sink = _Sink()
    with zipfile.ZipFile(sink, "w", zipfile.ZIP_DEFLATED) as archive:
        for source in sources:
            file = _open_regular(source)
            if file is None:
                continue
            with file:
                found = os.fstat(file.fileno())
                remaining = found.st_size if source.max_size is None else source.max_size
                info = _zip_info(source.name, found)
                with archive.open(info, "w", force_zip64=True) as target:
                    while remaining > 0:
                        chunk = file.read(min(remaining, _READ_CHUNK_BYTES))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        target.write(chunk)
                        if sink.pending >= _MIN_YIELD_BYTES:
                            yield sink.take()
            if sink.pending >= _MIN_YIELD_BYTES:
                yield sink.take()
    yield sink.take()


def clone_sources(
    root: str | os.PathLike[str], folder: str | os.PathLike[str], exclude: Sequence[str]
) -> Iterator[ZipSource]:
    """Files of a streamed folder download, named relative to ``folder``.

    ``folder`` is already validated by the caller. Without ``exclude`` the
    contents are those of ``AgentEnvService.create_workspace_zip``, including
    followed file links; with it, links are left out.
    """
    matcher = ExcludeMatcher(exclude)  # outside the generator: refuse right away
    real_root = os.path.realpath(root)
    rel = os.path.relpath(os.path.realpath(folder), real_root)
    base = WorkspacePath(root=real_root, rel="" if rel == "." else rel)
    follow = not exclude

    def generate() -> Iterator[ZipSource]:
        if any(p.startswith(".") or p == "__pycache__" for p in base.rel.split("/")):
            return
        for node in walk(base, matcher, clone=True, follow_file_links=follow):
            if not node.is_dir:
                path = os.path.join(base.root, node.rel)
                yield ZipSource(path, os.path.relpath(path, base.abs), follow_link=follow)

    return generate()


# ── Entries and archive ───────────────────────────────────────────────────────


def parse_since(since: str | None) -> int | None:
    """ISO date or time as microseconds since the epoch; no timezone = UTC."""
    if not since:
        return None
    try:
        parsed = datetime.fromisoformat(since)
    except ValueError:
        raise WorkspaceAccessError(
            400, "invalid_since", "'since' must be an ISO 8601 date or time"
        ) from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return (parsed - _EPOCH) // timedelta(microseconds=1)


def _iso_utc(mtime_us: int) -> str:
    return (_EPOCH + timedelta(microseconds=mtime_us)).isoformat()


def _select(
    target: WorkspacePath, matcher: ExcludeMatcher, since_us: int | None
) -> Iterator[Node]:
    """The target file itself, or everything below the target folder.

    ``since_us`` drops older files; folders always come through.
    """
    found = _stat_existing(target)
    nodes: Iterable[Node]
    if stat.S_ISDIR(found.st_mode):
        nodes = walk(target, matcher)
    else:
        nodes = [_node(target.rel, found)]
    for node in nodes:
        if node.is_dir or since_us is None or node.mtime_us >= since_us:
            yield node


@dataclass(slots=True)
class _FolderTotals:
    own_mtime_us: int
    size: int = 0
    files: int = 0
    newest_us: int | None = None

    def add(self, node: Node) -> None:
        self.size += node.size
        self.files += 1
        if self.newest_us is None or node.mtime_us > self.newest_us:
            self.newest_us = node.mtime_us


def list_entries(
    root: str | os.PathLike[str],
    path: str,
    *,
    depth: int = 1,
    since: str | None = None,
    exclude: Sequence[str] = (),
) -> dict[str, Any]:
    """Files and folders up to ``depth`` levels below ``path``, with sizes.

    Totals cover the whole subtree whatever ``depth`` and the entry cap are.
    """
    matcher = ExcludeMatcher(exclude)
    since_us = parse_since(since)
    target = resolve_path(root, path)
    prefix_length = len(target.rel) + 1 if target.rel else 0

    total = _FolderTotals(own_mtime_us=0)
    folders: dict[str, _FolderTotals] = {}
    listed_files: list[Node] = []
    for node in _select(target, matcher, since_us):
        if node.rel == target.rel:  # the target is a file
            total.add(node)
            listed_files.append(node)
            continue
        parts = node.rel[prefix_length:].split("/")
        if node.is_dir:
            if len(parts) <= depth:
                folders[node.rel] = _FolderTotals(own_mtime_us=node.mtime_us)
            continue
        total.add(node)
        if len(parts) <= depth:
            listed_files.append(node)
        ancestor = node.rel[:prefix_length]
        for part in parts[: min(len(parts) - 1, depth)]:
            ancestor += part
            folders[ancestor].add(node)
            ancestor += "/"

    entries = [
        {
            "path": rel,
            "type": "dir",
            "size": folder.size,
            "files": folder.files,
            "modified_at": _iso_utc(
                folder.own_mtime_us if folder.newest_us is None else folder.newest_us
            ),
        }
        for rel, folder in folders.items()
        if since_us is None or folder.files
    ]
    entries += [
        {
            "path": node.rel,
            "type": "file",
            "size": node.size,
            "files": 1,
            "modified_at": _iso_utc(node.mtime_us),
        }
        for node in listed_files
    ]
    # Shallow first and folders first, so that a folder full of files cannot
    # push its sibling folders over the cap.
    entries.sort(key=lambda e: (e["path"].count("/"), e["type"] != "dir", e["path"]))
    return {
        "path": target.rel,
        "total_size": total.size,
        "total_files": total.files,
        "truncated": len(entries) > MAX_ENTRIES,
        "entries": entries[:MAX_ENTRIES],
    }


def archive_sources(
    root: str | os.PathLike[str],
    path: str,
    *,
    since: str | None = None,
    max_bytes: int | None = None,
    exclude: Sequence[str] = (),
) -> list[ZipSource]:
    """The files of an archive, after checking their uncompressed total."""
    matcher = ExcludeMatcher(exclude)
    since_us = parse_since(since)
    target = resolve_path(root, path)
    files = [node for node in _select(target, matcher, since_us) if not node.is_dir]
    total_size = sum(node.size for node in files)
    if max_bytes is not None and total_size > max_bytes:
        raise WorkspaceAccessError(
            413,
            "too_large",
            f"The archive would hold {total_size} bytes, more than {max_bytes}",
            total_size=total_size,
            total_files=len(files),
        )
    return [
        ZipSource(os.path.join(target.root, node.rel), node.rel, max_size=node.size)
        for node in files
    ]


# ── Upload ────────────────────────────────────────────────────────────────────


class FileUpload:
    """One file written next to its target and moved into place when complete.

    Call ``open``, ``write`` and ``commit`` from worker threads and ``abort``
    in a ``finally``. The lock makes ``abort`` wait for a step that is still
    running after its awaiting task was cancelled.
    """

    def __init__(self, root: str | os.PathLike[str], path: str, *, overwrite: bool) -> None:
        self._root = root
        self._path = path
        self._overwrite = overwrite
        self._lock = threading.Lock()
        self._closed = False
        self._fd: int | None = None
        self._temp = ""
        self._folder_fd: int | None = None
        self._target = ""
        self._rel = ""
        self._size = 0

    @staticmethod
    def check_size(size: int) -> None:
        if size > MAX_UPLOAD_BYTES:
            raise WorkspaceAccessError(
                413,
                "too_large",
                f"The file is larger than {MAX_UPLOAD_BYTES} bytes",
                max_bytes=MAX_UPLOAD_BYTES,
            )

    def open(self, declared_size: int | None = None) -> None:
        """Check the target and create the temporary file."""
        with self._lock:
            self._ensure_usable()
            target = resolve_path(self._root, self._path)
            if not target.rel:
                raise _invalid_path("The workspace root is not a file")
            self._target, self._rel = target.abs, target.rel
            self._check_target()
            if declared_size is not None:
                self.check_size(declared_size)
            # Missing folders are created on commit, so a failed upload leaves
            # none behind. Until then the closest existing one holds the
            # temporary file: the same mount as the target.
            folder = os.path.dirname(self._target)
            while not os.path.lexists(folder):
                folder = os.path.dirname(folder)
            if not os.path.isdir(folder):
                raise _invalid_path("A parent of the path is not a folder")
            temp = f"{MUTAGEN_TEMPORARY_PREFIX}cinna-{uuid.uuid4().hex}"
            # Held so that the file is still found when its folder is renamed.
            self._folder_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            self._fd = os.open(
                temp,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
                0o600,
                dir_fd=self._folder_fd,
            )
            self._temp = temp

    def write(self, chunk: bytes) -> None:
        with self._lock:
            fd = self._ensure_open()
            self.check_size(self._size + len(chunk))
            view = memoryview(chunk)
            while view:
                view = view[os.write(fd, view) :]
            self._size += len(chunk)

    def commit(self) -> dict[str, Any]:
        """Move the complete file into place."""
        with self._lock:
            fd = self._ensure_open()
            # A link that replaced a folder since ``open`` would lead outside.
            if resolve_path(self._root, self._rel).abs != self._target:
                raise _not_allowed("The path changed during the upload")
            try:
                os.makedirs(os.path.dirname(self._target), exist_ok=True)
            except (FileExistsError, NotADirectoryError):
                raise _invalid_path("A parent of the path is not a folder") from None
            replaced = self._check_target()
            os.fchmod(fd, 0o644 if replaced is None else replaced.st_mode & 0o777)
            self._fd = None
            os.close(fd)
            if self._overwrite:
                os.replace(self._temp, self._target, src_dir_fd=self._folder_fd)
                self._temp = ""
            else:
                self._move_if_absent()
            self._closed = True
            return {"path": self._rel, "size": self._size}

    def abort(self) -> None:
        """Drop the temporary file. Does nothing after a commit."""
        with self._lock:
            self._closed = True
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None
            if self._temp:
                try:
                    os.unlink(self._temp, dir_fd=self._folder_fd)
                except FileNotFoundError:
                    pass
                self._temp = ""
            self._close_folder()

    def _close_folder(self) -> None:
        if self._folder_fd is not None:
            os.close(self._folder_fd)
            self._folder_fd = None

    def _ensure_usable(self) -> None:
        if self._closed:
            raise RuntimeError("The upload is already finished")

    def _ensure_open(self) -> int:
        self._ensure_usable()
        if self._fd is None:
            raise RuntimeError("The upload is not open")
        return self._fd

    def _file_exists(self) -> WorkspaceAccessError:
        return WorkspaceAccessError(
            409, "file_exists", f"The file already exists: {self._rel}"
        )

    def _check_target(self) -> os.stat_result | None:
        """The file to be replaced, ``None`` when there is none yet."""
        try:
            found = os.lstat(self._target)
        except FileNotFoundError:
            return None
        except NotADirectoryError:
            raise _invalid_path("A parent of the path is not a folder") from None
        except OSError:
            raise _invalid_path("The path is not valid") from None
        if not stat.S_ISREG(found.st_mode):
            raise _invalid_path("The path exists and is not a file")
        if not self._overwrite:
            raise self._file_exists()
        return found

    def _move_if_absent(self) -> None:
        """A hard link never replaces a file that appeared meanwhile."""
        try:
            os.link(self._temp, self._target, src_dir_fd=self._folder_fd)
        except FileExistsError:
            raise self._file_exists() from None
        except OSError:  # the mount has no hard links
            self._check_target()
            os.replace(self._temp, self._target, src_dir_fd=self._folder_fd)
            self._temp = ""
