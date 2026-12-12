"""Files an agent attaches to a draft: workspace paths that core pulls itself.

The agent names files in its workspace; core reads each one out of the
environment and ingests them with the send rules (J5), so what is checked is
what is actually there. Paths the send rules refuse (credentials, ``.env``,
``app-data/`` outside ``app-data/storage/``) are refused before anything is
pulled. Folders are refused: a message carries files.
"""
import logging
import os
from collections.abc import AsyncIterator
from contextlib import ExitStack
from pathlib import Path

import anyio.from_thread

from app.core.config import settings
from app.models.environments.environment import AgentEnvironment
from app.services.artifacts.artifact_ingest import (
    ArtifactIngestError,
    IngestResult,
    SourceFile,
    excluded_prefix,
    normalize_path,
)
from app.services.environments.environment_service import EnvironmentService
from app.services.messages.user_message_errors import UserMessageError
from app.services.messages.user_message_send_service import (
    ALLOWED_PREFIXES,
    UserMessageSendService,
)
from app.services.messages.user_message_storage import UserMessageStorage

logger = logging.getLogger(__name__)

_WORKSPACE_PREFIX = "/app/workspace/"
_FOLDER_CONTENT_TYPE = "application/zip"


def workspace_file_path(raw: str) -> str:
    """The workspace-relative path of a file to attach; 400 when refused."""
    path = (raw or "").strip()
    if path.startswith(_WORKSPACE_PREFIX):
        path = path[len(_WORKSPACE_PREFIX):]
    while path.startswith("./"):
        path = path[2:]
    path = path.rstrip("/")
    try:
        normalized, _ = normalize_path(path)
    except ArtifactIngestError as exc:
        raise UserMessageError(400, f"Invalid workspace path: {exc.message}") from exc
    record = excluded_prefix(normalized, ALLOWED_PREFIXES)
    if record is not None:
        raise UserMessageError(400, f"These files cannot be uploaded: {record}")
    return normalized


def pull_and_ingest(environment: AgentEnvironment, paths: list[str]) -> IngestResult:
    """Pull these workspace files and ingest them; the caller discards the result's scratch.

    Runs on a worker thread (a sync route); each pull runs on the event loop.
    """
    if environment.status != "running":
        raise UserMessageError(
            409, f"The agent's environment is {environment.status}; start it and try again"
        )
    scratch = UserMessageStorage.tmp_dir()
    try:
        pulled: list[tuple[str, Path]] = []
        total = 0
        for index, path in enumerate(paths):
            target = scratch / str(index)
            total += anyio.from_thread.run(_pull, environment, path, target)
            if total > settings.USER_MESSAGE_MAX_TOTAL_BYTES:
                raise UserMessageError(
                    413,
                    f"The files are larger than the {settings.USER_MESSAGE_MAX_TOTAL_BYTES} "
                    "byte limit for one message",
                )
            pulled.append((path, target))
        with ExitStack() as stack:
            sources = [
                SourceFile(path, stack.enter_context(open(target, "rb")))
                for path, target in pulled
            ]
            ingested = UserMessageSendService.ingest(sources)
        assert ingested is not None
        return ingested
    finally:
        UserMessageStorage.discard_tmp(scratch)


async def _pull(environment: AgentEnvironment, path: str, target: Path) -> int:
    """Copy one workspace file to ``target`` under the per-file cap; returns its size."""
    adapter = EnvironmentService.get_lifecycle_manager().get_adapter(environment)
    try:
        meta, stream = await adapter.fetch_workspace_item_for_artifact(path)
    except ValueError as exc:
        raise UserMessageError(400, str(exc) or f"Invalid workspace path: {path}") from exc
    except Exception as exc:  # noqa: BLE001 — adapter/transport failure
        logger.warning("Message file pull failed for env %s: %s", environment.id, type(exc).__name__)
        raise UserMessageError(
            502, "Could not read the workspace; is the environment healthy?"
        ) from exc
    if not meta.exists:
        await _close(stream)
        raise UserMessageError(404, f"{path} was not found in the workspace")
    if (meta.content_type or "").split(";")[0].strip().lower() == _FOLDER_CONTENT_TYPE:
        await _close(stream)
        raise UserMessageError(400, f"Folders can't be attached: {path}")
    cap = settings.USER_MESSAGE_MAX_FILE_BYTES
    if meta.size is not None and meta.size > cap:
        await _close(stream)
        raise _too_large(path, cap)
    size = 0
    try:
        with open(target, "wb") as out:
            async for chunk in stream:
                size += len(chunk)
                if size > cap:
                    raise _too_large(path, cap)
                out.write(chunk)
    except BaseException:
        await _close(stream)
        if target.exists():
            os.unlink(target)
        raise
    return size


def _too_large(path: str, cap: int) -> UserMessageError:
    return UserMessageError(413, f"{path} is larger than the {cap} byte limit for one file")


async def _close(stream: AsyncIterator[bytes]) -> None:
    aclose = getattr(stream, "aclose", None)
    if aclose is not None:
        try:
            await aclose()
        except Exception:  # noqa: BLE001
            pass
