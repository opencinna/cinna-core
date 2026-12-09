"""An upload to env-core over a real socket: success, early refusals and breaks."""
import asyncio
import json
import uuid
from unittest.mock import Mock

import pytest
import uvicorn
from fastapi import FastAPI
from starlette.requests import ClientDisconnect

# sys.path to app_core_base is set by tests/unit/conftest.py
from core.server import routes as env_routes
from app.services.cli.workspace_files_service import (
    EnvCoreAccess,
    WorkspaceFilesError,
    WorkspaceFilesService,
)
from app.services.environments.use_holds import Hold

CHUNK = b"x" * 65536


async def _put(handle, chunks):
    """Upload ``chunks`` to a server whose connections ``handle`` serves."""
    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        request = Mock()
        request.stream = chunks
        return await asyncio.wait_for(
            WorkspaceFilesService.put_file(
                EnvCoreAccess(f"http://127.0.0.1:{port}", {}),
                Hold(uuid.uuid4(), "transfer"),
                request,
                path="a.bin",
                overwrite=False,
            ),
            timeout=10,
        )


@pytest.mark.parametrize(
    "size", [0, 2, 5 * 1024 * 1024 + 1], ids=["empty", "small", "several-mb"]
)
def test_a_whole_upload_to_a_real_env_core_succeeds(size, tmp_path, monkeypatch):
    """Env-core's own route behind uvicorn, as in a container."""
    monkeypatch.setattr(env_routes.agent_env_service, "workspace_dir", tmp_path)
    app = FastAPI()
    app.include_router(env_routes.router)
    app.dependency_overrides[env_routes.verify_auth_token] = lambda: None
    content = (bytes(range(256)) * (size // 256 + 1))[:size]

    async def chunks():
        for start in range(0, size, len(CHUNK)):
            yield content[start : start + len(CHUNK)]
        yield b""  # as Starlette's ``Request.stream`` ends

    async def scenario():
        server = uvicorn.Server(
            uvicorn.Config(
                app, host="127.0.0.1", port=0, log_level="warning", ws="none"
            )
        )
        serving = asyncio.create_task(server.serve())
        try:
            while not server.started:
                assert not serving.done()
                await asyncio.sleep(0.01)
            port = server.servers[0].sockets[0].getsockname()[1]
            request = Mock()
            request.stream = chunks
            return await WorkspaceFilesService.put_file(
                EnvCoreAccess(f"http://127.0.0.1:{port}", {}),
                Hold(uuid.uuid4(), "transfer"),
                request,
                path="a.bin",
                overwrite=False,
            )
        finally:
            server.should_exit = True
            await serving

    written = asyncio.run(asyncio.wait_for(scenario(), timeout=30))

    assert (written.path, written.size) == ("a.bin", size)
    assert (tmp_path / "a.bin").read_bytes() == content


@pytest.mark.parametrize("hang_up", [False, True], ids=["keeps-open", "hangs-up"])
def test_refusal_before_the_end_of_the_upload_is_returned(hang_up):
    """The client has far more to send; it is not asked for the rest."""

    async def scenario():
        answered = asyncio.Event()
        sent_after_answer = 0

        async def refuse(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            await reader.readexactly(len(CHUNK))
            # Nothing is left unread: the close below is a FIN, not a reset.
            await asyncio.sleep(0.05)
            await reader.read(len(CHUNK))
            body = json.dumps({"detail": {"code": "file_exists", "message": "m"}}).encode()
            writer.write(
                b"HTTP/1.1 409 Conflict\r\nContent-Length: %d\r\n\r\n" % len(body) + body
            )
            await writer.drain()
            if hang_up:
                writer.close()
            await asyncio.sleep(0.05)
            answered.set()
            await reader.read()  # until the proxy hangs up
            writer.close()

        async def chunks():
            nonlocal sent_after_answer
            yield CHUNK
            await answered.wait()
            for _ in range(1000):
                sent_after_answer += 1
                yield CHUNK

        with pytest.raises(WorkspaceFilesError) as e:
            await _put(refuse, chunks)
        assert (e.value.status, e.value.code) == (409, "file_exists")
        assert sent_after_answer == 1

    asyncio.run(scenario())


def test_client_disconnect_leaves_the_upload_unfinished():
    """Env-core must not see the end of a chunked body, or it would keep the file."""

    async def scenario():
        received = asyncio.get_running_loop().create_future()

        async def collect(reader, writer):
            received.set_result(await reader.read())
            writer.close()

        async def chunks():
            yield b"half a file"
            raise ClientDisconnect

        with pytest.raises(ClientDisconnect):
            await _put(collect, chunks)
        data = await asyncio.wait_for(received, timeout=5)
        assert b"half a file" in data
        assert not data.endswith(b"0\r\n\r\n")

    asyncio.run(scenario())


def test_success_answer_before_the_end_of_the_upload_is_not_success():
    """The body was cut short, so a 2xx cannot be about the whole file."""

    async def scenario():
        answered = asyncio.Event()

        async def accept(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            await reader.readexactly(len(CHUNK))
            await asyncio.sleep(0.05)
            await reader.read(len(CHUNK))
            body = json.dumps({"path": "a.bin", "size": len(CHUNK)}).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body
            )
            await writer.drain()
            await asyncio.sleep(0.05)
            answered.set()
            await reader.read()
            writer.close()

        async def chunks():
            yield CHUNK
            await answered.wait()
            for _ in range(1000):
                yield CHUNK

        with pytest.raises(WorkspaceFilesError) as e:
            await _put(accept, chunks)
        assert (e.value.status, e.value.code) == (502, "environment_unreachable")

    asyncio.run(scenario())
