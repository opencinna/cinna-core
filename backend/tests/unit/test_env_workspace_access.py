"""
Unit tests for env-core's ``core/server/workspace_access.py``: exclude matcher,
path check, walk, streaming zip and upload commit.

The HTTP side is in ``test_env_workspace_files_routes.py``.

Run:
    cd backend && python -m pytest tests/unit/test_env_workspace_access.py -q
"""

import io
import os
import threading
import time
import zipfile
from pathlib import Path

import pytest

# sys.path to app_core_base is set by tests/unit/conftest.py
from core.server import workspace_access as wa

# cinna-cli, sync_session.NEVER_SYNC
NEVER_SYNC = [
    "/credentials/",
    "__pycache__/",
    "node_modules/",
    ".venv/",
    ".cinna/",
    ".mypy_cache/",
    ".pytest_cache/",
    ".DS_Store",
]


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    root.mkdir()
    return root


def put(root: Path, rel: str, content: bytes | str = b"x") -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content.encode() if isinstance(content, str) else content)
    return target


def unzip(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.testzip() is None
        return {name: archive.read(name) for name in archive.namelist()}


def walked(root: Path, patterns: list[str], path: str = "") -> set[str]:
    base = wa.resolve_path(root, path)
    return {n.rel for n in wa.walk(base, wa.ExcludeMatcher(patterns)) if not n.is_dir}


class TestMatcher:
    @pytest.mark.parametrize(
        ("patterns", "path", "is_dir", "excluded"),
        [
            ([], "a", False, False),
            # unanchored: any depth, files and folders
            (["a"], "a", False, True),
            (["a"], "x/y/a", True, True),
            (["a"], "A", False, False),
            (["a"], "ab", False, False),
            # anchored by a leading or an inner slash
            (["/a"], "a", False, True),
            (["/a"], "x/a", False, False),
            (["//a"], "x/a", False, False),
            (["a/b"], "a/b", False, True),
            (["a/b"], "x/a/b", False, False),
            # directories only
            (["a/"], "a", True, True),
            (["a/"], "x/a", True, True),
            (["a/"], "a", False, False),
            (["/a/"], "x/a", True, False),
            # wildcards
            (["*.log"], "x/y.log", False, True),
            (["*"], ".env", False, True),
            (["a*"], "a", False, True),
            (["a/*"], "a/b", False, True),
            (["a/*"], "a/b/c", False, False),
            (["a/*"], "a", True, False),
            (["a?c"], "abc", False, True),
            (["a?c"], "ac", False, False),
            (["a?c"], "a/c", False, False),
            (["?"], "é", False, True),
            (["a*b*c"], "aXbYbZc", False, True),
            # ** as a component
            (["**/a"], "a", False, True),
            (["**/a"], "x/y/a", False, True),
            (["a/**/b"], "a/b", False, True),
            (["a/**/b"], "a/x/y/b", False, True),
            (["a/**/*.py"], "a/x/y.py", False, True),
            (["a/**"], "a", True, True),
            (["a/**"], "a/b/c", False, True),
            (["a/**"], "ab", False, False),
            # ** inside a component
            (["/a**"], "abc", False, True),
            (["/a**"], "a/b", False, False),
            (["/a**/c"], "ab/c", False, True),
            (["/a**/c"], "ab/x/c", False, False),
            # escapes
            ([r"\*"], "*", False, True),
            ([r"\*"], "a", False, False),
            ([r"\!a"], "!a", False, True),
            ([r"\[a\]"], "[a]", False, True),
            (["!!a", "a"], "a", False, True),
            # Mutagen cleans the pattern before parsing it
            (["./a"], "x/a", False, True),
            (["a//b"], "a/b", False, True),
            (["a/../b/"], "x/b", True, True),
            (["."], "a", False, False),
            # order
            (["a", "!a"], "a", False, False),
            (["!a", "a"], "a", False, True),
            (["*.md", "!README.md", "/README.md"], "README.md", False, True),
            (["*.md", "!README.md", "/README.md"], "x/README.md", False, False),
        ],
    )
    def test_rules(self, patterns, path, is_dir, excluded):
        assert wa.ExcludeMatcher(patterns).excludes(path, is_dir) is excluded

    @pytest.mark.parametrize(
        "pattern",
        ["", "!", "/", "//", "!/", "/..", "[a]", "a{b,c}", "a\\", "a\\/", "a\0b", "a" * 1025],
    )
    def test_invalid_pattern(self, pattern):
        with pytest.raises(wa.WorkspaceAccessError) as error:
            wa.ExcludeMatcher([pattern])
        assert (error.value.status, error.value.code) == (400, "invalid_pattern")

    def test_limits(self):
        wa.ExcludeMatcher(["a" * 1024] * 200)
        with pytest.raises(wa.WorkspaceAccessError, match="200"):
            wa.ExcludeMatcher(["a"] * 201)

    def test_hostile_pattern_is_fast(self):
        pattern = "*a" * 500 + "b"
        assert not wa.ExcludeMatcher([pattern]).excludes("a" * 250, False)

    def test_reinclude_one_folder(self, ws):
        for rel in ("app-data/memory/m.md", "app-data/cache/c", "app-data/f", "files/a"):
            put(ws, rel)
        assert walked(ws, ["app-data/*", "!app-data/memory"]) == {
            "app-data/memory/m.md",
            "files/a",
        }
        # The folder itself is excluded, so it is never entered.
        assert walked(ws, ["app-data/", "!app-data/memory"]) == {"files/a"}

    def test_reinclude_two_levels_deep(self, ws):
        for rel in ("app-data/a/b/keep", "app-data/a/c/no", "app-data/x/no"):
            put(ws, rel)
        patterns = ["app-data/*", "!app-data/a", "app-data/a/*", "!app-data/a/b"]
        assert walked(ws, patterns) == {"app-data/a/b/keep"}

    def test_never_sync_list(self, ws):
        kept = {"scripts/run.py", "files/credentials/ok", ".env", "files/.venv"}
        for rel in kept | {
            "credentials/c.json",
            "scripts/__pycache__/run.pyc",
            "webapp/node_modules/x/index.js",
            ".venv/bin/python",
            ".cinna/state",
            "a/.mypy_cache/x",
            "a/.pytest_cache/x",
            "a/.DS_Store",
        }:
            put(ws, rel)
        assert walked(ws, NEVER_SYNC) == kept

    def test_excluded_folder_is_not_scanned(self, ws, monkeypatch):
        put(ws, "node_modules/a/b")
        put(ws, "files/a")
        scandir = os.scandir

        def guarded(path):
            assert "node_modules" not in str(path)
            return scandir(path)

        monkeypatch.setattr(wa.os, "scandir", guarded)
        assert walked(ws, ["node_modules/"]) == {"files/a"}

    def test_explicit_base_wins_over_patterns(self, ws):
        put(ws, "app-data/cache/a/b")
        assert walked(ws, ["app-data/*"], "app-data/cache") == {"app-data/cache/a/b"}


class TestPathCheck:
    @pytest.mark.parametrize(
        ("path", "rel"),
        [
            ("", ""),
            (".", ""),
            ("./files//a/", "files/a"),
            ("files/credentials/x", "files/credentials/x"),
            ("credentials2", "credentials2"),
            ("a..b/...", "a..b/..."),
        ],
    )
    def test_allowed(self, ws, path, rel):
        assert wa.resolve_path(ws, path).rel == rel

    @pytest.mark.parametrize(
        "path",
        [
            "..",
            "files/../files",
            "/etc/passwd",
            "/",
            "credentials",
            "./credentials",
            "credentials//x",
            "Credentials",
            "CREDENTIALS/x",
        ],
    )
    def test_refused(self, ws, path):
        (ws / "credentials").mkdir()
        self.assert_refused(ws, path)

    @staticmethod
    def assert_refused(ws, path):
        with pytest.raises(wa.WorkspaceAccessError) as error:
            wa.resolve_path(ws, path)
        assert (error.value.status, error.value.code) == (403, "path_not_allowed")

    @pytest.mark.parametrize("path", ["a\0b", "a\udcff"], ids=["nul", "surrogate"])
    def test_invalid(self, ws, path):
        with pytest.raises(wa.WorkspaceAccessError) as error:
            wa.resolve_path(ws, path)
        assert (error.value.status, error.value.code) == (400, "invalid_path")

    def test_links(self, ws, tmp_path):
        put(ws, "credentials/sub/c.json")
        put(ws, "files/a")
        (tmp_path / "outside").mkdir()
        (ws / "to-cred").symlink_to("credentials")
        (ws / "into-cred").symlink_to("credentials/sub")
        (ws / "out").symlink_to(tmp_path / "outside")
        (ws / "inside").symlink_to("files")
        for path in ("to-cred", "to-cred/new", "into-cred/c.json", "out", "out/new"):
            self.assert_refused(ws, path)
        assert wa.resolve_path(ws, "inside/a").rel == "files/a"

    def test_same_folder_under_another_name(self, ws, monkeypatch):
        """A mount can reach ``credentials/`` by a name that does not casefold to it."""
        put(ws, "credentials/c")
        put(ws, "alias/c")
        real_stat = os.stat

        def same_folder(path, **kwargs):
            return real_stat(str(path).replace("/alias", "/credentials"), **kwargs)

        monkeypatch.setattr(wa.os, "stat", same_folder)
        self.assert_refused(ws, "alias")
        self.assert_refused(ws, "alias/new/file")

    def test_credentials_is_a_link(self, ws):
        put(ws, "secret/c")
        (ws / "credentials").symlink_to("secret")
        self.assert_refused(ws, "secret/c")


class TestWalk:
    def test_skips(self, ws):
        put(ws, "files/.hidden/a")
        put(ws, "files/.mutagen-temporary-x")
        put(ws, "Credentials/c")
        (ws / "link").symlink_to("files")
        (ws / "files/link").symlink_to(".hidden/a")
        os.mkfifo(ws / "fifo")
        try:
            put(ws, os.fsdecode(b"bad-\xff"))
        except OSError:
            pass  # a file system that refuses the name has nothing to skip
        assert walked(ws, []) == {"files/.hidden/a"}


class TestStreamZip:
    def test_deflated_dates_and_mode(self, ws):
        old = put(ws, "old.txt", b"a" * 10_000)
        old.chmod(0o755)
        os.utime(old, (0, 0))
        put(ws, "empty", b"")
        data = b"".join(
            wa.stream_zip(
                [wa.ZipSource(str(old), "d/old.txt"), wa.ZipSource(str(ws / "empty"), "empty")]
            )
        )
        assert unzip(data) == {"d/old.txt": b"a" * 10_000, "empty": b""}
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            info = archive.getinfo("d/old.txt")
        assert info.compress_type == zipfile.ZIP_DEFLATED and info.compress_size < 1000
        assert info.date_time == (1980, 1, 1, 0, 0, 0)
        assert (info.external_attr >> 16) & 0o777 == 0o755

    @pytest.mark.parametrize("zone", ["Asia/Tokyo", "America/New_York"])
    def test_dates_are_utc_whatever_the_local_time_is(self, ws, monkeypatch, zone):
        path = put(ws, "a")
        os.utime(path, (1_800_000_000, 1_800_000_000))  # 2027-01-15 08:00:00 UTC
        monkeypatch.setenv("TZ", zone)
        time.tzset()
        try:
            data = b"".join(wa.stream_zip([wa.ZipSource(str(path), "a")]))
        finally:
            monkeypatch.undo()
            time.tzset()
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            assert archive.getinfo("a").date_time == (2027, 1, 15, 8, 0, 0)

    def test_no_sources_is_an_empty_zip(self):
        assert unzip(b"".join(wa.stream_zip([]))) == {}

    def test_vanished_fifo_link_and_folder_are_skipped(self, ws):
        put(ws, "ok", b"1")
        os.mkfifo(ws / "fifo")
        (ws / "link").symlink_to("ok")
        (ws / "folder").mkdir()
        names = ["gone", "fifo", "link", "folder", "ok"]
        sources = [wa.ZipSource(str(ws / name), name) for name in names]
        assert unzip(b"".join(wa.stream_zip(sources))) == {"ok": b"1"}

    @pytest.mark.parametrize("max_size", [None, 3_000_000], ids=["clone", "archive"])
    def test_growing_file_is_cut(self, ws, max_size):
        size = 3_000_000
        log = put(ws, "log", os.urandom(size))
        stream = wa.stream_zip([wa.ZipSource(str(log), "log", max_size=max_size)])
        data = next(stream)
        with log.open("ab") as file:
            file.write(b"more" * 100)
        assert len(unzip(data + b"".join(stream))["log"]) == size

    def test_streams_while_reading_and_closes_when_abandoned(self, ws, monkeypatch):
        put(ws, "a", os.urandom(3_000_000))
        put(ws, "b")
        opened = []
        real_open = wa._open_regular

        def recording(source):
            file = real_open(source)
            opened.append(file)
            return file

        monkeypatch.setattr(wa, "_open_regular", recording)
        stream = wa.stream_zip([wa.ZipSource(str(ws / n), n) for n in ("a", "b")])
        assert next(stream)[:2] == b"PK"
        assert len(opened) == 1 and not opened[0].closed
        stream.close()
        assert opened[0].closed and len(opened) == 1

    def test_read_error_breaks_the_stream(self, ws, monkeypatch):
        put(ws, "a")

        class Failing(io.FileIO):
            def read(self, size=-1):
                raise OSError("boom")

        monkeypatch.setattr(wa, "_open_regular", lambda source: Failing(source.path))
        with pytest.raises(OSError, match="boom"):
            list(wa.stream_zip([wa.ZipSource(str(ws / "a"), "a")]))


class TestFileUpload:
    def start(self, ws, *, overwrite=False) -> wa.FileUpload:
        upload = wa.FileUpload(ws, "new/a", overwrite=overwrite)
        upload.open()
        upload.write(b"mine")
        return upload

    def test_file_created_meanwhile(self, ws):
        upload = self.start(ws)
        put(ws, "new/a", b"theirs")
        with pytest.raises(wa.WorkspaceAccessError) as error:
            upload.commit()
        upload.abort()
        assert error.value.code == "file_exists"
        assert (ws / "new/a").read_bytes() == b"theirs"
        assert os.listdir(ws) == ["new"]

    def test_link_never_replaces(self, ws, monkeypatch):
        """The file appears after the last check, right before the link."""
        upload = self.start(ws)
        put(ws, "new/a", b"theirs")
        monkeypatch.setattr(upload, "_check_target", lambda: None)
        with pytest.raises(wa.WorkspaceAccessError) as error:
            upload.commit()
        upload.abort()
        assert error.value.code == "file_exists"
        assert (ws / "new/a").read_bytes() == b"theirs"

    def test_mount_without_hard_links(self, ws, monkeypatch):
        def no_links(*args, **kwargs):
            raise PermissionError("no hard links")

        monkeypatch.setattr(wa.os, "link", no_links)
        upload = self.start(ws)
        assert upload.commit() == {"path": "new/a", "size": 4}
        upload.abort()
        assert (ws / "new/a").read_bytes() == b"mine" and os.listdir(ws) == ["new"]

    def test_abort_waits_for_a_running_write(self, ws, monkeypatch):
        upload = self.start(ws)
        writing, go_on = threading.Event(), threading.Event()
        real_write = os.write

        def slow_write(fd, data):
            writing.set()
            assert go_on.wait(5)
            return real_write(fd, data)

        monkeypatch.setattr(wa.os, "write", slow_write)
        writer = threading.Thread(target=upload.write, args=(b"x",))
        writer.start()
        assert writing.wait(5)
        aborter = threading.Thread(target=upload.abort)
        aborter.start()
        aborter.join(0.1)
        assert aborter.is_alive()
        go_on.set()
        writer.join(5)
        aborter.join(5)
        assert os.listdir(ws) == []
        with pytest.raises(RuntimeError):
            upload.open()


class TestSwappedFolders:
    """A folder replaced by a link after a path was checked must not leak."""

    def _secret(self, ws: Path) -> None:
        (ws / "credentials").mkdir()
        (ws / "credentials" / "x.json").write_text("SECRET")
        (ws / "files" / "a").mkdir(parents=True)
        (ws / "files" / "a" / "x.json").write_text("public")

    def test_put_refuses_a_folder_swapped_for_a_link(self, ws):
        self._secret(ws)
        upload = wa.FileUpload(ws, "files/new/p.txt", overwrite=False)
        upload.open()
        upload.write(b"hi")
        os.symlink(ws / "credentials", ws / "files" / "new")
        with pytest.raises(wa.WorkspaceAccessError):
            upload.commit()
        upload.abort()
        assert os.listdir(ws / "credentials") == ["x.json"]

    def test_zip_skips_a_folder_swapped_for_a_link(self, ws):
        self._secret(ws)
        sources = wa.archive_sources(ws, "files")
        os.rename(ws / "files" / "a", ws / "files" / "b")
        os.symlink("../credentials", ws / "files" / "a")
        with zipfile.ZipFile(io.BytesIO(b"".join(wa.stream_zip(sources)))) as z:
            assert z.namelist() == []

    def test_walk_does_not_enter_a_swapped_folder(self, ws):
        self._secret(ws)
        base = wa.resolve_path(ws, "")
        nodes = wa.walk(base, wa.ExcludeMatcher())
        next(nodes)
        os.rename(ws / "files", ws / "files2")
        os.symlink("credentials", ws / "files")
        assert [n.rel for n in nodes if "x.json" in n.rel] == []

    def test_credentials_under_another_name_is_hidden(self, ws):
        (ws / "files" / "creds").mkdir(parents=True)
        (ws / "files" / "creds" / "k").write_text("S")
        os.symlink("files/creds", ws / "credentials")
        listed = [e["path"] for e in wa.list_entries(ws, "", depth=3)["entries"]]
        assert not any(p.endswith("k") for p in listed)
        assert wa.archive_sources(ws, "") == []

    def test_aborted_upload_leaves_no_temp_file_after_a_rename(self, ws):
        (ws / "d").mkdir()
        upload = wa.FileUpload(ws, "d/f.txt", overwrite=True)
        upload.open()
        os.rename(ws / "d", ws / "e")
        upload.abort()
        assert os.listdir(ws / "e") == []

    def test_a_stat_error_that_is_not_a_vanished_file_breaks_the_walk(self, ws, monkeypatch):
        (ws / "f").write_text("x")

        class Broken:
            name = "f"

            def is_symlink(self):
                return False

            def stat(self, follow_symlinks=True):
                raise OSError(5, "EIO")

        real_scandir = os.scandir

        class Scan:
            def __enter__(self):
                return [Broken()]

            def __exit__(self, *args):
                return False

        monkeypatch.setattr(wa.os, "scandir", lambda path: Scan())
        with pytest.raises(OSError):
            list(wa.walk(wa.resolve_path(ws, ""), wa.ExcludeMatcher(), clone=True))
        monkeypatch.setattr(wa.os, "scandir", real_scandir)
