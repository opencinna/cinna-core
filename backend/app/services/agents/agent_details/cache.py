"""AgentDetailsCacheService: the live custom Details file, cached on the env row.

Same shape as :class:`~app.services.agents.cli_commands_service.CLICommandsService`:
pulled after every backend-triggered action in the env (activation, stream
end, cron) and on every env-core ``WORKSPACE_FILES_CHANGED``. The end of an
action (``_FORCING_EVENT_TYPES``) always pulls: it is when the agent may have
written the file, and a 30 s window opened by the activation pull used to
swallow the pull after a short first turn. A watcher signal forces when it
names a Details path or names nothing (legacy alias, older env image). Every
read is bounded by ``REFRESH_TIMEOUT_SECONDS``: channel turns await the
terminal handlers inline, under the session lock. Stores the *resolved* winner
(format, raw text, warnings); the C4 HTML normalisation runs at serve time.
Readers never call the adapter, so reading Details never starts an
environment; the owner's explicit refresh (:meth:`fetch_bounded`) reads a
running environment only.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import UUID

from app.models.environments.environment import AgentEnvironment
from app.models.events.event import EventType
from app.services.agents.agent_details.custom_file import (
    ABSENT,
    DETAILS_HTML_PATH,
    DETAILS_MD_PATH,
    DETAILS_PATHS,
    MAX_DETAILS_BYTES,
    CustomResolution,
    FileProbe,
    resolve_custom,
)

logger = logging.getLogger(__name__)

#: env_id -> last fetch (UTC). Process-global, like the CLI-commands limiter.
_rate_limit_lock: dict[UUID, datetime] = {}
FORCE_REFRESH_TTL_SECONDS = 30
#: Upper bound on the owner's explicit refresh (two small reads of a local env).
REFRESH_TIMEOUT_SECONDS = 10.0

#: Post-action events that always pull, past the rate limit: the end of a turn
#: or cron run (the agent may have just written the file).
_FORCING_EVENT_TYPES = frozenset(
    {
        EventType.STREAM_COMPLETED,
        EventType.STREAM_ERROR,
        EventType.STREAM_INTERRUPTED,
        EventType.CRON_COMPLETED_OK,
        EventType.CRON_ERROR,
    }
)


class AgentDetailsCacheService:
    """Fetches, resolves and persists the env's ``docs/AGENT_DETAILS.*``."""

    @classmethod
    def is_rate_limited(cls, environment_id: UUID) -> bool:
        last = _rate_limit_lock.get(environment_id)
        if last is None:
            return False
        return (datetime.now(UTC) - last).total_seconds() < FORCE_REFRESH_TTL_SECONDS

    @classmethod
    def _mark_rate_limit(cls, environment_id: UUID) -> None:
        _rate_limit_lock[environment_id] = datetime.now(UTC)

    @classmethod
    async def fetch(
        cls, environment: AgentEnvironment, db_session=None
    ) -> CustomResolution | None:
        """Probe both paths through the env adapter, resolve them and persist
        the winner. Both absent clears the cache (a deletion is a change). An
        adapter error records ``agent_details_error`` and keeps the previous
        copy; it returns ``None`` then."""
        from app.services.environments.environment_service import EnvironmentService

        adapter = EnvironmentService.get_lifecycle_manager().get_adapter(environment)
        try:
            probes = {path: await cls._probe(adapter, path) for path in DETAILS_PATHS}
        except Exception as exc:
            logger.warning(
                "agent_details_fetch_failure agent_id=%s env_id=%s reason=adapter_error: %s",
                environment.agent_id,
                environment.id,
                exc,
            )
            cls._persist(environment, db_session, error="adapter_error")
            return None

        resolution = resolve_custom(probes[DETAILS_HTML_PATH], probes[DETAILS_MD_PATH])
        cls._persist(environment, db_session, resolution=resolution)
        cls._mark_rate_limit(environment.id)
        logger.info(
            "agent_details_fetch_success agent_id=%s env_id=%s format=%s warnings=%s",
            environment.agent_id,
            environment.id,
            resolution.format,
            resolution.warnings,
        )
        return resolution

    @classmethod
    async def fetch_bounded(
        cls,
        environment: AgentEnvironment,
        db_session=None,
        timeout: float = REFRESH_TIMEOUT_SECONDS,
    ) -> CustomResolution | None:
        """:meth:`fetch` under ``timeout`` seconds. Never raises: a timeout
        records ``agent_details_error="timeout"``, an unexpected error is
        logged; both return ``None`` and the previous copy stays."""
        try:
            return await asyncio.wait_for(
                cls.fetch(environment, db_session=db_session), timeout=timeout
            )
        except TimeoutError:
            logger.warning(
                "agent_details_fetch_failure agent_id=%s env_id=%s reason=timeout after %ss",
                environment.agent_id,
                environment.id,
                timeout,
            )
            cls._persist(environment, db_session, error="timeout")
        except Exception as exc:
            logger.warning(
                "agent_details_fetch_failure agent_id=%s env_id=%s reason=unexpected: %s",
                environment.agent_id,
                environment.id,
                exc,
                exc_info=True,
            )
        return None

    @classmethod
    async def refresh_after_action(
        cls, environment: AgentEnvironment, db_session=None, force: bool = False
    ) -> None:
        """Best-effort bounded pull (:meth:`fetch_bounded`, never raises);
        skipped inside the 30 s window unless ``force``."""
        if not force and cls.is_rate_limited(environment.id):
            logger.debug(
                "agent_details refresh skipped for env %s: rate limited",
                environment.id,
            )
            return
        await cls.fetch_bounded(environment, db_session=db_session)

    @classmethod
    async def handle_post_action_event(cls, event_data: dict) -> None:
        """Post-action event handler (see ``app/main.py`` wiring). The end of
        an action (``_FORCING_EVENT_TYPES``) bypasses the rate limit, as does a
        ``changed_files`` naming either reserved path and a watcher signal
        naming no files; anything else stays rate-limited."""
        try:
            meta = event_data.get("meta", {}) or {}
            environment_id = meta.get("environment_id")
            if not environment_id:
                return
            changed_files = meta.get("changed_files") or []
            event_type = event_data.get("type")
            force = (
                event_type in _FORCING_EVENT_TYPES
                or any(path in changed_files for path in DETAILS_PATHS)
                or (
                    event_type == EventType.WORKSPACE_FILES_CHANGED
                    and not changed_files
                )
            )
            from app.core.db import create_session

            with create_session() as session:
                env = session.get(AgentEnvironment, UUID(environment_id))
                if env is None:
                    return
                await cls.refresh_after_action(env, db_session=session, force=force)
        except Exception as exc:
            logger.warning(
                "agent_details handle_post_action_event failed (%s): %s",
                event_data.get("type"),
                exc,
                exc_info=True,
            )

    # ── helpers ────────────────────────────────────────────────────

    @classmethod
    async def _probe(cls, adapter, path: str) -> FileProbe:
        meta, stream = await adapter.fetch_workspace_item_with_meta(path)
        try:
            if not meta.exists:
                return ABSENT
            if meta.content_type and "zip" in meta.content_type:
                return ABSENT  # a folder at the reserved path, zipped by env-core
            if meta.size is not None and meta.size > MAX_DETAILS_BYTES:
                return FileProbe(exists=True, size=meta.size)
            data = await cls._read_bounded(stream, MAX_DETAILS_BYTES + 1)
            return FileProbe(exists=True, size=meta.size, data=data)
        finally:
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception:  # noqa: BLE001 — closing is best-effort
                    pass

    @staticmethod
    async def _read_bounded(stream: AsyncIterator[bytes], limit: int) -> bytes:
        chunks: list[bytes] = []
        total = 0
        async for chunk in stream:
            chunks.append(chunk)
            total += len(chunk)
            if total >= limit:
                break
        return b"".join(chunks)[:limit]

    @classmethod
    def _persist(
        cls,
        environment: AgentEnvironment,
        db_session,
        *,
        resolution: CustomResolution | None = None,
        error: str | None = None,
    ) -> None:
        def _write(sess) -> None:
            env = sess.get(AgentEnvironment, environment.id)
            if env is None:
                return
            if resolution is not None:
                env.agent_details_format = resolution.format
                env.agent_details_content = resolution.text
                env.agent_details_warnings = list(resolution.warnings)
                env.agent_details_fetched_at = datetime.now(UTC)
                env.agent_details_error = None
            else:
                env.agent_details_error = error
            sess.add(env)
            sess.commit()

        try:
            if db_session is not None:
                _write(db_session)
            else:
                from app.core.db import create_session

                with create_session() as sess:
                    _write(sess)
        except Exception as exc:
            logger.warning(
                "agent_details cache persist failed for env %s: %s",
                environment.id,
                exc,
                exc_info=True,
            )
