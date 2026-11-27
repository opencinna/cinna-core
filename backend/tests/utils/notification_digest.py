"""Drive the notification-digest sweep and intercept its email, for tests.

EXEMPTION from Rule 1 (``backend/tests/README.md`` — no ``app.services``
imports in ``tests/api/``), and a deliberate, structural one. The scheduler
that runs ``NotificationDigestService.run_sweep`` never ticks under pytest (it
is gated behind ``settings.TESTING``), and there is no HTTP surface for a sweep
tick, so this module is the only test surface the sweep has. It follows the
precedent of ``tests/utils/status_repair.py``: the necessary ``app.services``
import lives here so individual test files stay free of it.

Assertions on the sweep use the returned ``DigestSweepResult`` counts and the
``send_email`` mock's calls (``email_to``, ``subject``, ``html_content``),
never the database.
"""
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sqlmodel import Session

from app.core.config import settings
from app.services.notifications.notification_digest_service import (
    DigestSweepResult,
    NotificationDigestService,
)

SEND_EMAIL_TARGET = "app.services.notifications.notification_digest_service.send_email"


def run_digest_sweep(
    db: Session, *, minutes_ahead: int = 11, now: datetime | None = None
) -> DigestSweepResult:
    """Run one sweep tick ``minutes_ahead`` minutes in the future (or at ``now``).

    Rows are stamped with the real clock when enqueued, so a tick at +11 minutes
    makes every freshly queued user due (the minimum age is 10 minutes).
    """
    return NotificationDigestService.run_sweep(
        db, now=now or datetime.now(UTC) + timedelta(minutes=minutes_ahead)
    )


@contextmanager
def digest_email_patched(
    *,
    success: bool = True,
    side_effect: Exception | None = None,
    emails_enabled: bool = True,
) -> Iterator[MagicMock]:
    """Intercept the digest email at ``notification_digest_service``'s binding.

    Also pins ``settings.emails_enabled`` in either direction (the container's
    default is mailcatcher, i.e. on). With ``success=False`` the mock returns an
    SMTP response whose ``success`` is False; ``side_effect`` makes it raise.
    """
    host = "smtp.example.com" if emails_enabled else ""
    with ExitStack() as stack:
        stack.enter_context(patch.object(settings, "SMTP_HOST", host))
        stack.enter_context(patch.object(settings, "SMTP_USER", "admin@example.com"))
        stack.enter_context(patch.object(settings, "EMAILS_FROM_EMAIL", "info@example.com"))
        mock = stack.enter_context(
            patch(
                SEND_EMAIL_TARGET,
                MagicMock(
                    return_value=SimpleNamespace(success=success),
                    side_effect=side_effect,
                ),
            )
        )
        yield mock
