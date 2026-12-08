"""Streaming responses that hold their environment until they have ended."""

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import anyio
from sqlmodel import update
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from app.core.db import create_session
from app.models import AgentEnvironment
from app.services.cli.sync_activity_tracker import sync_activity_tracker
from app.services.environments.use_holds import Hold

logger = logging.getLogger(__name__)

#: How long each closing step may take before the hold is released anyway.
CLOSE_TIMEOUT_SECONDS = 5


def record_use(hold: Hold) -> None:
    """Count the hold's request as activity now. Never raises for a DB error."""
    if hold.kind in ("exec", "wake"):
        sync_activity_tracker.touch(hold.env_id)
    try:
        with create_session() as db:
            db.exec(
                update(AgentEnvironment)
                .where(AgentEnvironment.id == hold.env_id)
                .values(last_activity_at=datetime.now(UTC))
            )
            db.commit()
    except Exception as e:
        logger.warning(f"Could not record activity of environment {hold.env_id}: {e}")


def end_use(hold: Hold) -> None:
    """Record activity, then release: an automatic suspend sees one or the other."""
    try:
        record_use(hold)
    finally:
        hold.release()


class HeldStreamingResponse(StreamingResponse):
    """A ``StreamingResponse`` that owns a hold and always releases it.

    A ``finally`` in the body iterator is not enough: when the client goes away,
    Starlette leaves an iterator parked at a ``yield`` unclosed, and one that was
    never started has no ``finally`` to run.

    Args:
        hold: Released when the response ends, however it ends. Until the
            response is called, the route is responsible for it.
        run_lease_seconds: The hold's lease from the start of the response. An
            iterator may renew it.
        on_close: Runs after the body iterator is closed.
    """

    def __init__(
        self,
        content: Any,
        *,
        hold: Hold,
        run_lease_seconds: float,
        on_close: Callable[[], Awaitable[None]] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(content, **kwargs)
        self._hold = hold
        self._run_lease_seconds = run_lease_seconds
        self._on_close = on_close

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            self._hold.renew(self._run_lease_seconds)
            await super().__call__(scope, receive, send)
        finally:
            try:
                await self._close_step(getattr(self.body_iterator, "aclose", None))
                await self._close_step(self._on_close)
            finally:
                end_use(self._hold)

    async def _close_step(self, close: Callable[[], Awaitable[None]] | None) -> None:
        if close is None:
            return
        # Shielded: the client may be gone and this task's scope cancelled.
        with anyio.move_on_after(CLOSE_TIMEOUT_SECONDS, shield=True) as limit:
            try:
                await close()
            except Exception as e:
                logger.warning(
                    f"Closing a response of environment {self._hold.env_id} failed: {e!r}"
                )
        if limit.cancelled_caught:
            logger.warning(
                f"Closing a response of environment {self._hold.env_id} timed out"
            )
