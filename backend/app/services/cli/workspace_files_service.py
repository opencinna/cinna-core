"""Workspace clone, listing, archive and upload for the CLI, proxied to env-core.

The caller holds the environment (``CLIService.hold_running_environment``).
No error message contains the environment's URL or auth token: never put the
text of an httpx exception into one.
"""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any, TypeVar

import anyio
import httpx
from fastapi import Request
from sqlmodel import Session, SQLModel

from app.models import AgentEnvironment
from app.models.cli.workspace_files import WorkspaceEntries, WorkspaceFileWritten
from app.services.cli.held_response import HeldStreamingResponse
from app.services.environments.use_holds import Hold

logger = logging.getLogger(__name__)

#: Same limits as env-core's ``workspace_access.py``.
MAX_UPLOAD_BYTES = 100 * 1024 * 1024
MAX_EXCLUDE_PATTERNS = 200
MAX_EXCLUDE_PATTERN_LENGTH = 1024

#: Lease of a transfer's hold, renewed with every chunk: a stalled client loses it.
TRANSFER_LEASE_SECONDS = 600
#: How long closing the connection to env-core may take.
CLOSE_TIMEOUT_SECONDS = 5

#: Sent by env-core when it applied the ``exclude`` patterns.
SCOPE_APPLIED_HEADER = "X-Cinna-Scope-Applied"

# The long read timeout is for an old env-core, which builds its whole zip
# before it answers.
_TIMEOUT = httpx.Timeout(connect=30, read=600, write=60, pool=30)

ResultT = TypeVar("ResultT", bound=SQLModel)


class WorkspaceFilesError(Exception):
    """A refusal or failure with the status and coded ``detail`` for the CLI."""

    def __init__(self, status: int, detail: dict[str, Any]) -> None:
        super().__init__(detail.get("message"))
        self.status = status
        self.detail = detail

    @property
    def code(self) -> str:
        return self.detail["code"]


def _error(status: int, code: str, message: str, **extra: Any) -> WorkspaceFilesError:
    return WorkspaceFilesError(status, {"code": code, "message": message, **extra})


def _unreachable(message: str) -> WorkspaceFilesError:
    return _error(502, "environment_unreachable", message)


def _too_large() -> WorkspaceFilesError:
    return _error(
        413,
        "too_large",
        f"The file is larger than {MAX_UPLOAD_BYTES} bytes",
        max_bytes=MAX_UPLOAD_BYTES,
    )


@dataclass(frozen=True)
class EnvCoreAccess:
    """Where env-core listens, and the headers it wants."""

    base_url: str
    headers: dict[str, str] = field(repr=False)


class _EarlyAnswerWatch:
    """Notices that env-core answered, or hung up, before the upload's end.

    httpx reads the response only after the whole body is sent. Going on would
    cost the client the full upload for a refusal, and lose the refusal when
    env-core closes the connection meanwhile.

    Works for a direct ``http://`` connection only: there, nothing but an answer
    can arrive at this point. Ending the body early would let env-core commit a
    cut file if something else (TLS records, a proxy) made the socket readable.
    """

    def __init__(self) -> None:
        self._stream: Any = None

    async def trace(self, event: str, info: dict[str, Any]) -> None:
        """httpx's ``trace`` request extension."""
        if event == "connection.connect_tcp.complete":
            self._stream = info["return_value"]

    @property
    def answered(self) -> bool:
        return self._stream is not None and bool(
            self._stream.get_extra_info("is_readable")
        )


class WorkspaceFilesService:
    # ── Checks before anything is woken ──────────────────────────────────

    @staticmethod
    def check_exclude(patterns: Sequence[str]) -> None:
        """Refuse what env-core's ``ExcludeMatcher`` would refuse."""
        if len(patterns) > MAX_EXCLUDE_PATTERNS:
            raise _error(
                400,
                "invalid_pattern",
                f"More than {MAX_EXCLUDE_PATTERNS} exclude patterns",
            )
        for pattern in patterns:
            if len(pattern) > MAX_EXCLUDE_PATTERN_LENGTH:
                raise _error(
                    400,
                    "invalid_pattern",
                    f"A pattern is longer than {MAX_EXCLUDE_PATTERN_LENGTH} characters",
                )
            if not WorkspaceFilesService._is_valid_pattern(pattern):
                raise _error(
                    400, "invalid_pattern", f"Invalid exclude pattern: {pattern!r}"
                )

    @staticmethod
    def _is_valid_pattern(pattern: str) -> bool:
        glob = pattern.removeprefix("!").rstrip("/")
        if not glob or "\0" in glob:
            return False
        chars = iter(glob)
        for char in chars:
            if char == "\\":
                if next(chars, None) is None:
                    return False
            elif char in "[{":
                return False
        return True

    @staticmethod
    def check_upload_size(request: Request) -> None:
        """Refuse an upload whose ``Content-Length`` is over the cap."""
        declared = request.headers.get("content-length", "")
        if declared.isdecimal() and int(declared) > MAX_UPLOAD_BYTES:
            raise _too_large()

    # ── Requests ─────────────────────────────────────────────────────────

    @staticmethod
    def get_access(db: Session, environment: AgentEnvironment) -> EnvCoreAccess:
        """Read what a request needs, then give the DB connection back.

        A transfer can take many minutes and must not keep a pooled connection.
        """
        # Lazy: it pulls in the whole sessions domain.
        from app.services.sessions.message_service import MessageService

        access = EnvCoreAccess(
            base_url=MessageService.get_environment_url(environment),
            headers=MessageService.get_auth_headers(environment),
        )
        db.commit()
        return access

    @staticmethod
    async def stream_clone(
        access: EnvCoreAccess, hold: Hold, exclude: list[str]
    ) -> HeldStreamingResponse:
        """The whole workspace. An old env-core ignores both parameters."""
        response, close = await WorkspaceFilesService._open_stream(
            access,
            # The workspace root. httpx would shorten ".../download/." to
            # ".../download", which env-core only redirects.
            "/workspace/download/",
            {"stream": "1", "exclude": exclude},
        )
        headers = {"Content-Disposition": 'attachment; filename="workspace.tar.gz"'}
        if SCOPE_APPLIED_HEADER in response.headers:
            headers[SCOPE_APPLIED_HEADER] = response.headers[SCOPE_APPLIED_HEADER]
        # The body is a zip. Old CLIs know this label and look at the content.
        return WorkspaceFilesService._held_response(
            response, close, hold, "application/tar+gzip", headers
        )

    @staticmethod
    async def stream_archive(
        access: EnvCoreAccess, hold: Hold, params: dict[str, Any]
    ) -> HeldStreamingResponse:
        """A file or folder as a zip with workspace-relative names."""
        response, close = await WorkspaceFilesService._open_stream(
            access, "/workspace/archive", params, newer_route=True
        )
        headers = {"Content-Disposition": 'attachment; filename="workspace.zip"'}
        return WorkspaceFilesService._held_response(
            response, close, hold, "application/zip", headers
        )

    @staticmethod
    async def list_entries(
        access: EnvCoreAccess, params: dict[str, Any]
    ) -> WorkspaceEntries:
        return await WorkspaceFilesService._fetch(
            WorkspaceEntries, access, "GET", "/workspace/entries", params
        )

    @staticmethod
    async def put_file(
        access: EnvCoreAccess,
        hold: Hold,
        request: Request,
        *,
        path: str,
        overwrite: bool,
    ) -> WorkspaceFileWritten:
        """Forward the request's body.

        An exception from the body, such as ``ClientDisconnect``, breaks the
        request to env-core off, which then keeps nothing.
        """
        watch = _EarlyAnswerWatch()
        ended_early = False

        async def body() -> AsyncIterator[bytes]:
            nonlocal ended_early
            sent = 0
            async for chunk in request.stream():
                if watch.answered:
                    ended_early = True
                    return
                sent += len(chunk)
                if sent > MAX_UPLOAD_BYTES:
                    raise _too_large()
                hold.renew(TRANSFER_LEASE_SECONDS)
                if chunk:
                    yield chunk

        written = await WorkspaceFilesService._fetch(
            WorkspaceFileWritten,
            access,
            "PUT",
            "/workspace/file",
            {"path": path, "overwrite": overwrite},
            headers={"Content-Type": "application/octet-stream"},
            content=body(),
            extensions={"trace": watch.trace},
        )
        # Not ``watch.answered``: the connection is closed by now, and a closed
        # socket counts as readable.
        if ended_early:
            # The body was cut short, so env-core cannot have the whole file.
            raise _unreachable("The environment answered before the upload ended")
        return written

    # ── Transport ────────────────────────────────────────────────────────

    @staticmethod
    def _new_client() -> httpx.AsyncClient:
        # No proxy from the process environment: env-core is a neighbour
        # container, and ``_EarlyAnswerWatch`` needs a direct connection.
        return httpx.AsyncClient(timeout=_TIMEOUT, trust_env=False)

    @staticmethod
    async def _send(
        client: httpx.AsyncClient,
        access: EnvCoreAccess,
        method: str,
        path: str,
        params: dict[str, Any],
        *,
        newer_route: bool,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """Send and return the still unread 200 response; raise for any other."""
        try:
            request = client.build_request(
                method,
                f"{access.base_url}{path}",
                params={k: v for k, v in params.items() if v is not None},
                # The raw bytes are passed on, without a Content-Encoding.
                headers={
                    **access.headers,
                    "Accept-Encoding": "identity",
                    **(headers or {}),
                },
                **kwargs,
            )
            response = await client.send(request, stream=True)
            if response.status_code == 200:
                return response
            await response.aread()
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            logger.warning(f"Env-core request {method} {path} failed: {e!r}")
            raise _unreachable("Cannot connect to the environment") from e
        raise WorkspaceFilesService._refusal(response, newer_route=newer_route)

    @staticmethod
    def _refusal(response: httpx.Response, *, newer_route: bool) -> WorkspaceFilesError:
        status = response.status_code
        try:
            detail = response.json()["detail"]
        except (ValueError, KeyError, TypeError):
            detail = None
        if (
            status >= 400
            and isinstance(detail, dict)
            and isinstance(detail.get("code"), str)
        ):
            return WorkspaceFilesError(status, detail)
        if newer_route and status in (404, 405):
            return _error(
                501,
                "environment_update_required",
                "This environment is too old for this request. Rebuild it and try again.",
            )
        return _unreachable(f"The environment answered with status {status}")

    @staticmethod
    async def _fetch(
        result: type[ResultT],
        access: EnvCoreAccess,
        method: str,
        path: str,
        params: dict[str, Any],
        **kwargs: Any,
    ) -> ResultT:
        async with WorkspaceFilesService._new_client() as client:
            response = await WorkspaceFilesService._send(
                client, access, method, path, params, newer_route=True, **kwargs
            )
            try:
                return result.model_validate_json(await response.aread())
            except httpx.HTTPError as e:
                logger.warning(f"Env-core response to {method} {path} broke off: {e!r}")
                raise _unreachable("The connection to the environment broke off") from e
            except ValueError as e:
                raise _unreachable("The environment sent an unexpected answer") from e

    @staticmethod
    async def _open_stream(
        access: EnvCoreAccess,
        path: str,
        params: dict[str, Any],
        *,
        newer_route: bool = False,
    ) -> tuple[httpx.Response, Callable[[], Awaitable[None]]]:
        """Wait for env-core's headers, so that its errors keep their status.

        Returns the open response and the function that closes it.
        """
        client = WorkspaceFilesService._new_client()
        try:
            response = await WorkspaceFilesService._send(
                client, access, "GET", path, params, newer_route=newer_route
            )
        except BaseException:
            with anyio.move_on_after(CLOSE_TIMEOUT_SECONDS, shield=True):
                await client.aclose()
            raise

        async def close() -> None:
            try:
                await response.aclose()
            finally:
                await client.aclose()

        return response, close

    @staticmethod
    def _held_response(
        response: httpx.Response,
        close: Callable[[], Awaitable[None]],
        hold: Hold,
        media_type: str,
        headers: dict[str, str],
    ) -> HeldStreamingResponse:
        async def body() -> AsyncIterator[bytes]:
            # An error from env-core is raised: the client must see a broken
            # transfer, not a short archive.
            async with aclosing(response.aiter_raw()) as chunks:
                async for chunk in chunks:
                    hold.renew(TRANSFER_LEASE_SECONDS)
                    yield chunk

        return HeldStreamingResponse(
            body(),
            hold=hold,
            run_lease_seconds=TRANSFER_LEASE_SECONDS,
            on_close=close,
            media_type=media_type,
            headers={**headers, "X-Accel-Buffering": "no"},
        )
