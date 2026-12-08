"""
Unit tests for env-core's workspace file routes in ``core/server/routes.py``:
``/workspace/entries``, ``/workspace/archive``, ``PUT /workspace/file`` and the
``stream`` / ``exclude`` parameters of ``/workspace/download``.

Matcher, path check and zip details are in ``test_env_workspace_access.py``.

Run:
    cd backend && python -m pytest tests/unit/test_env_workspace_files_routes.py -q
"""

import asyncio
import io
import os
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

# sys.path to app_core_base is set by tests/unit/conftest.py
from core.server import routes as env_routes
from core.server import workspace_access as wa

READ_ROUTES = {"entries": "/workspace/entries", "archive": "/workspace/archive"}


@pytest.fixture
def ws(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setattr(env_routes.agent_env_service, "workspace_dir", root)
    return root


@pytest.fixture
def app(ws) -> FastAPI:
    app = FastAPI()
    app.include_router(env_routes.router)
    app.dependency_overrides[env_routes.verify_auth_token] = lambda: None
    return app


@pytest.fixture
def client(app) -> TestClient:
    return TestClient(app)


def put(root: Path, rel: str, content: bytes = b"x", mtime: int | None = None) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    if mtime is not None:
        os.utime(target, (mtime, mtime))
    return target


def unzip(response) -> dict[str, bytes]:
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.testzip() is None
        return {name: archive.read(name) for name in archive.namelist()}


def assert_error(response, status: int, code: str, **extra) -> None:
    assert response.status_code == status, response.text
    detail = response.json()["detail"]
    assert detail.pop("message")
    assert detail == {"code": code, **extra}


def paths(response) -> list[str]:
    assert response.status_code == 200, response.text
    return [entry["path"] for entry in response.json()["entries"]]


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("GET", "/workspace/entries"),
        ("GET", "/workspace/archive"),
        ("PUT", "/workspace/file?path=a"),
    ],
)
def test_routes_need_the_agent_token(app, ws, monkeypatch, method, url):
    app.dependency_overrides.clear()
    monkeypatch.setattr(env_routes, "token_required", lambda: True)
    monkeypatch.setattr(env_routes, "current_agent_token", lambda: "secret")
    assert TestClient(app).request(method, url).status_code in (401, 403)
    assert os.listdir(ws) == []


@pytest.mark.parametrize("url", READ_ROUTES.values(), ids=READ_ROUTES)
class TestSharedErrors:
    def test_codes(self, client, ws, url):
        (ws / "credentials").mkdir()
        assert_error(client.get(url, params={"path": "nope"}), 404, "path_not_found")
        assert_error(client.get(url, params={"path": "../x"}), 403, "path_not_allowed")
        assert_error(client.get(url, params={"path": "credentials"}), 403, "path_not_allowed")
        assert_error(client.get(url, params={"path": "a\0"}), 400, "invalid_path")
        assert_error(client.get(url, params={"path": "a" * 300}), 400, "invalid_path")
        assert_error(client.get(url, params={"since": "yesterday"}), 400, "invalid_since")
        assert_error(client.get(url, params={"exclude": "[a]"}), 400, "invalid_pattern")


class TestEntries:
    def test_payload(self, client, ws):
        put(ws, "files/sub/b", b"12345", mtime=1_700_000_100)
        put(ws, "files/a", b"123", mtime=1_700_000_000)
        put(ws, ".env", b"1", mtime=1_700_000_000)
        put(ws, "credentials/c", b"secret")
        (ws / "empty").mkdir()
        os.utime(ws / "empty", (1_700_000_200, 1_700_000_200))

        assert client.get("/workspace/entries").json() == {
            "path": "",
            "total_size": 9,
            "total_files": 3,
            "truncated": False,
            "entries": [
                {
                    "path": "empty",
                    "type": "dir",
                    "size": 0,
                    "files": 0,
                    "modified_at": "2023-11-14T22:16:40+00:00",
                },
                {
                    "path": "files",
                    "type": "dir",
                    "size": 8,
                    "files": 2,
                    "modified_at": "2023-11-14T22:15:00+00:00",
                },
                {
                    "path": ".env",
                    "type": "file",
                    "size": 1,
                    "files": 1,
                    "modified_at": "2023-11-14T22:13:20+00:00",
                },
            ],
        }

    def test_depth(self, client, ws):
        put(ws, "top/a/b/c", b"123")
        put(ws, "top/f", b"1")

        def get(depth):
            return client.get("/workspace/entries", params={"path": "top", "depth": depth})

        for depth in (0, 1, 2):
            body = get(depth).json()
            assert (body["path"], body["total_size"], body["total_files"]) == ("top", 4, 2)
        assert paths(get(0)) == []
        assert paths(get(1)) == ["top/a", "top/f"]
        assert paths(get(2)) == ["top/a", "top/f", "top/a/b"]
        assert [e["size"] for e in get(2).json()["entries"]] == [3, 1, 3]
        assert get(21).status_code == get(-1).status_code == 422

    def test_file_as_path(self, client, ws):
        put(ws, "files/a", b"123")
        body = client.get("/workspace/entries", params={"path": "files/a", "depth": 0}).json()
        assert (body["path"], body["total_size"], body["total_files"]) == ("files/a", 3, 1)
        [entry] = body["entries"]
        assert (entry["path"], entry["type"]) == ("files/a", "file")

    def test_since(self, client, ws):
        put(ws, "old/a", mtime=1_700_000_000)
        put(ws, "new/a", b"12", mtime=1_700_000_100)
        put(ws, "new/old", mtime=1_700_000_000)
        (ws / "empty").mkdir()
        for since in (
            "2023-11-14T22:15:00",
            "2023-11-14T22:15:00Z",
            "2023-11-15T00:15:00+02:00",
        ):
            response = client.get("/workspace/entries", params={"since": since, "depth": 2})
            assert paths(response) == ["new", "new/a"]
            assert response.json()["total_size"] == 2

    def test_since_accepts_its_own_modified_at(self, client, ws):
        target = put(ws, "a")
        os.utime(target, ns=(1_700_000_000_123_456_789, 1_700_000_000_123_456_789))
        since = client.get("/workspace/entries").json()["entries"][0]["modified_at"]
        assert paths(client.get("/workspace/entries", params={"since": since})) == ["a"]

    def test_exclude(self, client, ws):
        put(ws, "app/node_modules/x", b"12345")
        put(ws, "app/a.py", b"1")
        put(ws, "app/b.log", b"12")
        response = client.get(
            "/workspace/entries", params={"exclude": ["node_modules/", "*.log"], "depth": 2}
        )
        assert paths(response) == ["app", "app/a.py"]
        assert response.json()["total_size"] == 1

    def test_truncation_keeps_folders_and_totals(self, client, ws, monkeypatch):
        monkeypatch.setattr(wa, "MAX_ENTRIES", 3)
        for index in range(5):
            put(ws, f"a{index}")
        put(ws, "z1/f")
        put(ws, "z2/f")
        response = client.get("/workspace/entries", params={"depth": 2})
        assert paths(response) == ["z1", "z2", "a0"]
        body = response.json()
        assert body["truncated"] is True
        assert (body["total_files"], body["total_size"]) == (7, 7)


class TestArchive:
    def test_names_and_filters(self, client, ws):
        put(ws, "files/sub/b", b"new", mtime=1_700_000_100)
        put(ws, "files/.a", b"old", mtime=1_700_000_000)
        put(ws, "other")
        put(ws, "credentials/c")

        def get(**params):
            return unzip(client.get("/workspace/archive", params=params))

        assert set(get()) == {"files/sub/b", "files/.a", "other"}
        assert get(path="files") == {"files/sub/b": b"new", "files/.a": b"old"}
        assert get(path="files/sub/b") == {"files/sub/b": b"new"}
        assert get(path="files", since="2023-11-14T22:15:00Z") == {"files/sub/b": b"new"}
        assert get(path="files", exclude="sub/") == {"files/.a": b"old"}
        assert get(path="files", since="2100-01-01") == {}

    def test_max_bytes(self, client, ws):
        put(ws, "a", b"123")
        put(ws, "b", b"45")
        response = client.get("/workspace/archive", params={"max_bytes": 4})
        assert_error(response, 413, "too_large", total_size=5, total_files=2)
        assert len(unzip(client.get("/workspace/archive", params={"max_bytes": 5}))) == 2


class TestPutFile:
    def put(self, client, path, content=b"data", **params):
        return client.put("/workspace/file", params={"path": path, **params}, content=content)

    def test_new_file_with_parents(self, client, ws):
        response = self.put(client, "./files//new/a.bin")
        assert response.status_code == 200
        assert response.json() == {"path": "files/new/a.bin", "size": 4}
        target = ws / "files/new/a.bin"
        assert target.read_bytes() == b"data"
        assert target.stat().st_mode & 0o777 == 0o644
        assert os.listdir(target.parent) == ["a.bin"] and os.listdir(ws) == ["files"]

    def test_empty_file(self, client, ws):
        assert self.put(client, "a", b"").json() == {"path": "a", "size": 0}
        assert (ws / "a").read_bytes() == b""

    def test_exists_and_overwrite(self, client, ws):
        target = put(ws, "run.sh", b"old")
        target.chmod(0o750)
        assert_error(self.put(client, "run.sh"), 409, "file_exists")
        assert target.read_bytes() == b"old"
        assert self.put(client, "run.sh", overwrite="true").status_code == 200
        assert target.read_bytes() == b"data"
        assert target.stat().st_mode & 0o777 == 0o750
        assert os.listdir(ws) == ["run.sh"]

    def test_refused_targets(self, client, ws):
        put(ws, "file")
        (ws / "folder").mkdir()
        for path in ("", ".", "folder", "file/child", "file/a/b", "a" * 300):
            assert_error(self.put(client, path, overwrite="true"), 400, "invalid_path")
        for path in ("credentials/x", "../x", "/x"):
            assert_error(self.put(client, path), 403, "path_not_allowed")
        assert client.put("/workspace/file").status_code == 422
        assert sorted(os.listdir(ws)) == ["file", "folder"]

    def test_too_large(self, client, ws, monkeypatch):
        monkeypatch.setattr(wa, "MAX_UPLOAD_BYTES", 5)

        def chunks():
            yield b"123"
            yield b"456"

        assert_error(self.put(client, "new/a", b"123456"), 413, "too_large", max_bytes=5)
        assert_error(self.put(client, "new/a", chunks()), 413, "too_large", max_bytes=5)
        assert os.listdir(ws) == []
        assert self.put(client, "new/a", b"12345").status_code == 200

    @pytest.mark.parametrize("cancelled", [False, True], ids=["disconnect", "cancelled"])
    def test_interrupted_upload_leaves_nothing(self, app, ws, cancelled):
        seen_while_uploading = []
        scope = {
            "type": "http",
            "method": "PUT",
            "path": "/workspace/file",
            "query_string": b"path=new/a",
            "headers": [],
        }
        messages = iter([{"type": "http.request", "body": b"part", "more_body": True}])

        async def receive():
            message = next(messages, None)
            if message:
                return message
            seen_while_uploading.extend(os.listdir(ws))
            if cancelled:
                raise asyncio.CancelledError
            return {"type": "http.disconnect"}

        async def send(message):
            pass

        if cancelled:
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(app(scope, receive, send))
        else:
            asyncio.run(app(scope, receive, send))
        [temporary] = seen_while_uploading
        assert temporary.startswith(".mutagen-temporary-cinna-")
        assert os.listdir(ws) == []


class TestDownload:
    @pytest.fixture
    def tree(self, ws, tmp_path) -> Path:
        put(tmp_path, "outside.txt", b"outside")
        put(ws, "scripts/run.py", b"run")
        put(ws, "scripts/__pycache__/run.pyc")
        put(ws, "files/.hidden/a")
        put(ws, "files/.dot")
        put(ws, "files/a.txt", b"a")
        put(ws, "credentials/c.json", b"c")
        (ws / "empty").mkdir()
        (ws / "files/link.txt").symlink_to("a.txt")
        (ws / "files/out.txt").symlink_to(tmp_path / "outside.txt")
        (ws / "files/broken").symlink_to("nowhere")
        (ws / "linked-folder").symlink_to("scripts")
        return ws

    @pytest.mark.parametrize("path", ["%2E", "files"])
    def test_stream_has_the_same_contents(self, client, tree, path):
        old = client.get(f"/workspace/download/{path}")
        new = client.get(f"/workspace/download/{path}", params={"stream": 1})
        assert "content-length" in old.headers and "content-length" not in new.headers
        assert unzip(new) == unzip(old)
        assert old.headers["content-disposition"] == new.headers["content-disposition"]
        assert "x-cinna-scope-applied" not in new.headers
        prefix = "" if path == "files" else "files/"
        assert unzip(new)[f"{prefix}out.txt"] == b"outside"

    def test_exclude(self, client, tree):
        def get(*patterns):
            params = {"stream": 1, "exclude": list(patterns)}
            response = client.get("/workspace/download/%2E", params=params)
            assert response.headers["x-cinna-scope-applied"] == "1"
            return set(unzip(response))

        assert get("nothing") == {"scripts/run.py", "files/a.txt", "credentials/c.json"}
        assert get("/credentials/", "/scripts") == {"files/a.txt"}

    def test_invalid_pattern(self, client, tree):
        response = client.get("/workspace/download/%2E", params={"stream": 1, "exclude": "{a}"})
        assert_error(response, 400, "invalid_pattern")

    def test_exclude_needs_stream(self, client, tree):
        response = client.get("/workspace/download/%2E", params={"exclude": "files/"})
        assert "x-cinna-scope-applied" not in response.headers
        assert "files/a.txt" in unzip(response)

    def test_file_ignores_stream(self, client, tree):
        response = client.get("/workspace/download/files/a.txt", params={"stream": 1})
        assert response.content == b"a" and response.headers["content-length"] == "1"


def test_zip_response_closes_its_generator(ws):
    closed = []

    def body():
        try:
            yield b"x"
            yield b"y"
        finally:
            closed.append(True)

    iterator = env_routes._ClosingIterator(body())
    assert next(iterator) == b"x"
    iterator.close()
    assert closed == [True]
    with pytest.raises(StopIteration):
        next(iterator)
