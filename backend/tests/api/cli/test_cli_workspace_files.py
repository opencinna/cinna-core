"""
CLI workspace routes: the proxy between the CLI and env-core.

  GET /cli/agents/{id}/workspace          clone, optionally scoped
  GET /cli/agents/{id}/workspace/entries
  GET /cli/agents/{id}/workspace/archive
  PUT /cli/agents/{id}/workspace/file

``httpx.MockTransport`` stands in for env-core. What env-core itself does is in
``tests/unit/test_env_workspace_files_routes.py``; the answer to an unfinished
upload is in ``tests/unit/test_workspace_upload_early_answer.py``.
"""
import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from tests.utils.agent import create_agent_via_api, get_agent
from tests.utils.background_tasks import drain_tasks
from tests.utils.cli import cli_auth_headers, create_setup_token, exchange_setup_token
from tests.utils.environment import (
    is_environment_held,
    set_environment_auth_token,
    set_environment_status,
)

_BASE = f"{settings.API_V1_STR}/cli"
_SERVICE = "app.services.cli.workspace_files_service"
_ENSURE_RUNNING = "app.services.cli.cli_service.CLIService.ensure_environment_running"
_TOKEN = "env-secret-token"

_ENTRIES = {
    "path": "files",
    "total_size": 3,
    "total_files": 1,
    "truncated": False,
    "entries": [
        {
            "path": "files/a.txt",
            "type": "file",
            "size": 3,
            "files": 1,
            "modified_at": "2026-12-08T10:00:00.000001+00:00",
        }
    ],
}

#: Method, path and query of the three file routes.
_FILE_ROUTES = [
    pytest.param("GET", "/workspace/entries", id="entries"),
    pytest.param("GET", "/workspace/archive", id="archive"),
    pytest.param("PUT", "/workspace/file?path=a.txt", id="file"),
]


@dataclass
class _Cli:
    client: TestClient
    agent_id: str
    env_id: str
    headers: dict[str, str]

    def url(self, path: str) -> str:
        return f"{_BASE}/agents/{self.agent_id}{path}"

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        return self.client.request(method, self.url(path), headers=self.headers, **kwargs)


@pytest.fixture
def cli(client: TestClient, superuser_token_headers: dict[str, str], db: Session) -> _Cli:
    """An agent with a running environment and a CLI token."""
    agent = create_agent_via_api(client, superuser_token_headers)
    drain_tasks()
    agent = get_agent(client, superuser_token_headers, agent["id"])
    env_id = agent["active_environment_id"]
    set_environment_status(db, env_id, "running")
    set_environment_auth_token(db, env_id, _TOKEN)
    setup = create_setup_token(client, superuser_token_headers, agent["id"])
    exchange = exchange_setup_token(client, setup["token"], machine_name="Files Machine")
    return _Cli(client, agent["id"], env_id, cli_auth_headers(exchange["cli_token"]))


@contextmanager
def _env_core(
    handler: Callable[[httpx.Request], httpx.Response],
) -> Iterator[list[httpx.Request]]:
    """Answer the proxy's requests with ``handler``; yields the requests seen."""
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        response = handler(request)
        if response.is_closed:
            # Built from bytes or JSON, so already read: make it streamable again.
            response = httpx.Response(
                response.status_code,
                headers=response.headers,
                stream=httpx.ByteStream(response.content),
            )
        return response

    with patch(
        f"{_SERVICE}.WorkspaceFilesService._new_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(record)),
    ):
        yield seen


def _refusal(status: int, code: str, **extra) -> httpx.Response:
    return httpx.Response(
        status, json={"detail": {"code": code, "message": "from env-core", **extra}}
    )


def _assert_coded(r: httpx.Response, status: int, code: str) -> dict:
    assert r.status_code == status, r.text
    detail = r.json()["detail"]
    assert detail["code"] == code
    assert detail["message"]
    return detail


# ── Clone ────────────────────────────────────────────────────────────────────


def test_clone_scope_header_and_errors(cli: _Cli) -> None:
    """
    1. With exclude: patterns reach env-core in order; its scope header is passed on
    2. An old env-core sends no header → neither does the proxy
    3. No exclude → none is sent
    4. Env-core failure → 502 with a string detail
    5. Invalid pattern → coded 400, env-core is not asked
    """
    held: list[bool] = []

    def new_env_core(request: httpx.Request) -> httpx.Response:
        async def body():
            held.append(is_environment_held(cli.env_id))
            yield b"PK-one"
            yield b"PK-two"

        scoped = {"X-Cinna-Scope-Applied": "1"} if "exclude" in request.url.params else {}
        return httpx.Response(200, headers=scoped, content=body())

    # ── Phase 1: scoped ──────────────────────────────────────────────────
    patterns = ["app-data/*", "!app-data/memory", "/credentials/"]
    with _env_core(new_env_core) as seen:
        r = cli.request("GET", "/workspace", params={"exclude": patterns})
    assert r.status_code == 200, r.text
    assert r.content == b"PK-onePK-two"
    assert r.headers["x-cinna-scope-applied"] == "1"
    assert r.headers["x-accel-buffering"] == "no"
    assert r.headers["content-type"] == "application/tar+gzip"
    assert r.headers["content-disposition"] == 'attachment; filename="workspace.tar.gz"'
    assert seen[0].url.path == "/workspace/download/"
    assert seen[0].url.params["stream"] == "1"
    assert seen[0].url.params.get_list("exclude") == patterns
    assert seen[0].headers["authorization"] == f"Bearer {_TOKEN}"
    assert held == [True]
    assert not is_environment_held(cli.env_id)

    # ── Phase 2: old env-core ────────────────────────────────────────────
    with _env_core(lambda _: httpx.Response(200, content=b"PK")):
        r = cli.request("GET", "/workspace", params={"exclude": patterns})
    assert r.status_code == 200
    assert "x-cinna-scope-applied" not in r.headers

    # ── Phase 3: unscoped ────────────────────────────────────────────────
    with _env_core(new_env_core) as seen:
        r = cli.request("GET", "/workspace")
    assert r.status_code == 200
    assert "exclude" not in seen[0].url.params
    assert "x-cinna-scope-applied" not in r.headers

    # ── Phase 4: failures keep the string detail ─────────────────────────
    for status in (404, 500):
        with _env_core(lambda _, s=status: httpx.Response(s, json={"detail": "x"})):
            r = cli.request("GET", "/workspace")
        assert r.status_code == 502
        assert r.json()["detail"] == f"The environment answered with status {status}"
    assert not is_environment_held(cli.env_id)

    # ── Phase 5: invalid pattern ─────────────────────────────────────────
    with _env_core(new_env_core) as seen:
        r = cli.request("GET", "/workspace", params={"exclude": "a[b]"})
    _assert_coded(r, 400, "invalid_pattern")
    assert seen == []


@pytest.mark.parametrize("path", ["/workspace", "/workspace/entries", "/workspace/archive"])
def test_invalid_patterns_are_refused_before_a_wake(
    cli: _Cli, db: Session, path: str
) -> None:
    set_environment_status(db, cli.env_id, "suspended")
    invalid = [
        [""],
        ["!"],
        ["/"],
        ["!//"],
        ["a\0b"],
        ["a[b"],
        ["{a,b}"],
        ["a\\"],
        ["a\\/"],
        ["ok", "a\\\\["],
        ["!" + "a" * 1024],
        ["a"] * 201,
    ]
    with patch(_ENSURE_RUNNING, AsyncMock()) as wake:
        for patterns in invalid:
            r = cli.request("GET", path, params={"exclude": patterns})
            _assert_coded(r, 400, "invalid_pattern")
    wake.assert_not_called()

    set_environment_status(db, cli.env_id, "running")
    body = _ENTRIES if path.endswith("entries") else {}
    valid = ["a\\[b", "\\{", "!" + "a" * 1023, "/a/", "**/x?", *["a"] * 195]
    with _env_core(lambda _: httpx.Response(200, json=body)) as seen:
        r = cli.request("GET", path, params={"exclude": valid})
    assert r.status_code == 200, r.text
    assert seen[0].url.params.get_list("exclude") == valid


# ── File routes ──────────────────────────────────────────────────────────────


def test_entries_archive_and_put_are_passed_through(cli: _Cli) -> None:
    """Parameters reach env-core unchanged and its answers come back."""
    since = "2026-12-08T10:00:00+01:00"

    with _env_core(lambda _: httpx.Response(200, json=_ENTRIES)) as seen:
        r = cli.request(
            "GET",
            "/workspace/entries",
            params={"path": "files", "depth": 0, "since": since, "exclude": ["a", "!b"]},
        )
    assert r.status_code == 200, r.text
    assert r.json() == _ENTRIES
    assert seen[0].url.path == "/workspace/entries"
    assert seen[0].url.params.multi_items() == [
        ("path", "files"),
        ("depth", "0"),
        ("since", since),
        ("exclude", "a"),
        ("exclude", "!b"),
    ]

    with _env_core(lambda _: httpx.Response(200, content=b"PK-zip")) as seen:
        r = cli.request(
            "GET",
            "/workspace/archive",
            params={"path": "files", "since": since, "max_bytes": 10},
        )
    assert r.status_code == 200, r.text
    assert r.content == b"PK-zip"
    assert r.headers["content-type"] == "application/zip"
    assert seen[0].url.params.multi_items() == [
        ("path", "files"),
        ("since", since),
        ("max_bytes", "10"),
    ]

    with _env_core(
        lambda request: httpx.Response(
            200, json={"path": "a b.txt", "size": len(request.content)}
        )
    ) as seen:
        r = cli.request(
            "PUT",
            "/workspace/file",
            params={"path": "a b.txt", "overwrite": "true"},
            content=b"raw \x00 body",
        )
    assert r.status_code == 200, r.text
    assert r.json() == {"path": "a b.txt", "size": 10}
    assert seen[0].method == "PUT"
    assert seen[0].content == b"raw \x00 body"
    assert dict(seen[0].url.params) == {"path": "a b.txt", "overwrite": "true"}

    # Refused here, so env-core's own 422 never shows up.
    for method, path in (
        ("GET", "/workspace/entries?depth=21"),
        ("GET", "/workspace/archive?max_bytes=-1"),
        ("PUT", "/workspace/file"),
    ):
        assert cli.request(method, path).status_code == 422
    assert not is_environment_held(cli.env_id)


@pytest.mark.parametrize(("method", "path"), _FILE_ROUTES)
def test_file_route_access_and_wake_errors(
    cli: _Cli,
    superuser_token_headers: dict[str, str],
    db: Session,
    method: str,
    path: str,
) -> None:
    """
    1. No token / user JWT / other agent → 401 or 403 with a string detail
    2. Suspended → woken, then proxied
    3. Failed activation → 409 environment_unavailable without env-core's URL
    4. Wake outlasts the deadline → 504 wake_timeout
    5. Stopped → 409 environment_unavailable
    """
    client = cli.client
    # ── Phase 1: access ──────────────────────────────────────────────────
    assert client.request(method, cli.url(path)).status_code in (401, 403)
    r = client.request(method, cli.url(path), headers=superuser_token_headers)
    assert r.status_code == 401
    other = create_agent_via_api(client, superuser_token_headers)
    r = client.request(method, f"{_BASE}/agents/{other['id']}{path}", headers=cli.headers)
    assert r.status_code == 403
    assert isinstance(r.json()["detail"], str)

    # ── Phase 2: suspended → woken ───────────────────────────────────────
    set_environment_status(db, cli.env_id, "suspended")
    with _env_core(lambda _: _refusal(404, "path_not_found")) as seen:
        r = cli.request(method, path)
    _assert_coded(r, 404, "path_not_found")
    assert len(seen) == 1

    # ── Phase 3: failed activation ───────────────────────────────────────
    set_environment_status(db, cli.env_id, "suspended")
    error = RuntimeError("Server error for url 'http://agent-x:8000/config'")
    with patch(_ENSURE_RUNNING, AsyncMock(side_effect=error)):
        r = cli.request(method, path)
    detail = _assert_coded(r, 409, "environment_unavailable")
    assert detail["message"] == "Server error for url '[environment]'"

    # ── Phase 4: deadline ────────────────────────────────────────────────
    async def slow_wake(*_args, **_kwargs) -> None:
        await asyncio.sleep(0.5)

    with (
        patch("app.api.routes.cli.WAKE_TIMEOUT_SECONDS", 0.05),
        patch(_ENSURE_RUNNING, AsyncMock(side_effect=slow_wake)),
    ):
        r = cli.request(method, path)
    _assert_coded(r, 504, "wake_timeout")

    # ── Phase 5: cannot be woken ─────────────────────────────────────────
    set_environment_status(db, cli.env_id, "stopped")
    _assert_coded(cli.request(method, path), 409, "environment_unavailable")
    assert not is_environment_held(cli.env_id)


@pytest.mark.parametrize(("method", "path"), _FILE_ROUTES)
def test_file_route_upstream_errors(cli: _Cli, method: str, path: str) -> None:
    """
    1. Old env-core: 404 / 405 without a code → 501 environment_update_required
    2. Coded refusals keep status and extra fields, also a 404
    3. Other failures → 502, without env-core's URL or token
    The hold is gone after each.
    """

    def call(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Response:
        with _env_core(handler):
            r = cli.request(method, path)
        assert not is_environment_held(cli.env_id)
        return r

    # ── Phase 1: old env-core ────────────────────────────────────────────
    for status, body in (
        (404, {"json": {"detail": "Not Found"}}),
        (405, {"json": {"detail": "Method Not Allowed"}}),
        (404, {"text": "nope"}),
        (404, {"json": ["detail"]}),
    ):
        r = call(lambda _, s=status, b=body: httpx.Response(s, **b))
        _assert_coded(r, 501, "environment_update_required")

    # ── Phase 2: coded refusals ──────────────────────────────────────────
    r = call(lambda _: _refusal(404, "path_not_found"))
    _assert_coded(r, 404, "path_not_found")
    r = call(lambda _: _refusal(403, "path_not_allowed"))
    _assert_coded(r, 403, "path_not_allowed")
    r = call(lambda _: _refusal(413, "too_large", total_size=9, total_files=2))
    assert _assert_coded(r, 413, "too_large") == {
        "code": "too_large",
        "message": "from env-core",
        "total_size": 9,
        "total_files": 2,
    }

    # ── Phase 3: other failures ──────────────────────────────────────────
    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"{request.url} {request.headers['authorization']}")

    failures = [
        unreachable,
        lambda _: httpx.Response(500, json={"detail": "[Errno 28] disk full"}),
        lambda _: httpx.Response(401, json={"detail": "Invalid token"}),
        lambda _: httpx.Response(307, headers={"Location": "http://elsewhere/"}),
    ]
    if "archive" not in path:
        failures.append(lambda _: httpx.Response(200, text="not json"))
    for failure in failures:
        r = call(failure)
        _assert_coded(r, 502, "environment_unreachable")
        assert "http://" not in r.text
        assert _TOKEN not in r.text


# ── Ends of a stream, upload cap ─────────────────────────────────────────────


@pytest.mark.parametrize("path", ["/workspace", "/workspace/archive"])
def test_upstream_error_mid_stream_breaks_the_transfer(cli: _Cli, path: str) -> None:
    async def body():
        yield b"PK-one"
        raise httpx.ReadError("env-core died")

    with (
        _env_core(lambda _: httpx.Response(200, content=body())),
        pytest.raises(httpx.ReadError),
    ):
        cli.request("GET", path)
    assert not is_environment_held(cli.env_id)


@pytest.mark.parametrize("path", ["/workspace", "/workspace/archive"])
def test_client_gone_mid_stream_releases_hold_and_upstream(cli: _Cli, path: str) -> None:
    class EndlessStream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield b"PK-one"
            await asyncio.Event().wait()

        async def aclose(self) -> None:
            self.closed = True

    stream = EndlessStream()

    # Raw ASGI: TestClient cannot leave in the middle of a response.
    async def leave_after_first_chunk() -> bytes:
        got_chunk = asyncio.Event()
        received = b""
        url = cli.url(path)

        async def receive() -> dict:
            await got_chunk.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            nonlocal received
            if message.get("body"):
                received += message["body"]
                assert is_environment_held(cli.env_id)
                got_chunk.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": url,
            "raw_path": url.encode(),
            "root_path": "",
            "query_string": b"",
            "headers": [(b"host", b"testserver")]
            + [(k.lower().encode(), v.encode()) for k, v in cli.headers.items()],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
            "state": {},
        }
        await asyncio.wait_for(cli.client.app(scope, receive, send), timeout=10)
        return received

    with _env_core(lambda _: httpx.Response(200, stream=stream)):
        assert asyncio.run(leave_after_first_chunk()) == b"PK-one"
    assert stream.closed
    assert not is_environment_held(cli.env_id)


def test_put_cap_with_and_without_content_length(cli: _Cli, db: Session) -> None:
    """
    1. Declared size over the cap → 413 before a wake
    2. Undeclared: exactly the cap passes, one byte more → 413
    """
    path = "/workspace/file?path=a.bin"

    # ── Phase 1: declared ────────────────────────────────────────────────
    set_environment_status(db, cli.env_id, "suspended")
    with patch(_ENSURE_RUNNING, AsyncMock()) as wake:
        r = cli.client.put(
            cli.url(path),
            headers={**cli.headers, "Content-Length": str(100 * 1024 * 1024 + 1)},
            content=b"x",
        )
    assert _assert_coded(r, 413, "too_large")["max_bytes"] == 100 * 1024 * 1024
    wake.assert_not_called()

    # ── Phase 2: undeclared ──────────────────────────────────────────────
    set_environment_status(db, cli.env_id, "running")

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"path": "a.bin", "size": len(request.content)})

    with patch(f"{_SERVICE}.MAX_UPLOAD_BYTES", 8), _env_core(answer) as seen:
        r = cli.request("PUT", path, content=iter([b"1234", b"5678"]))
        assert r.json() == {"path": "a.bin", "size": 8}
        r = cli.request("PUT", path, content=iter([b"1234", b"56789"]))
    assert _assert_coded(r, 413, "too_large")["max_bytes"] == 8
    assert len(seen) == 1
    assert not is_environment_held(cli.env_id)
