"""Single source of truth for the system-notification types.

The catalog defines which notifications exist, their user-facing copy, defaults,
email template, subject builder, dedup scope and delivery mode. Both the
settings API and the dispatch services read from it.

Adding an *immediate* notification type requires only:

    1. a new ``NotificationType`` enum value,
    2. a matching ``NOTIFICATION_CATALOG`` entry,
    3. a built email template under ``email-templates/build/``.

Adding a *digest* notification type requires:

    1. a new ``NotificationType`` enum value,
    2. a matching ``NOTIFICATION_CATALOG`` entry with ``delivery=DIGEST``,
    3. a ``DigestTopic`` (relevance filter, section renderer, subject) in a
       topic module. No template: every topic renders into the shared
       ``notification_digest.html``.

No service or route changes are needed.

Topic modules are imported here at module level, so they may import only
``app.models.*``, ``app.core.config`` and ``notification_catalog_types``; any
service code is imported inside their function bodies.
"""

import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

from app.core.config import settings
from app.services.improvement import improvement_digest
from app.services.notifications.notification_catalog_types import (
    DeliveryMode,
    DigestGroup,
    DigestItem,
    DigestSection,
    DigestTopic,
)

__all__ = [
    "NOTIFICATION_CATALOG",
    "DeliveryMode",
    "DigestGroup",
    "DigestItem",
    "DigestSection",
    "DigestTopic",
    "NotificationType",
    "NotificationTypeMeta",
]


class NotificationType(str, Enum):
    """Catalog keys for system notifications."""

    SESSION_ERROR = "session_error"
    MODEL_DEPRECATED = "model_deprecated"
    PLUGIN_SYNC_FAILED = "plugin_sync_failed"
    ENVIRONMENT_CRITICAL = "environment_critical"
    IMPROVEMENT_REQUESTS = "improvement_requests"
    USER_MESSAGE = "user_message"


@dataclass(frozen=True)
class NotificationTypeMeta:
    """Per-type metadata driving copy, defaults, and rendering."""

    label: str
    description: str
    default_email_enabled: bool
    # IMMEDIATE types are sent by ``notify()``; DIGEST types are queued by
    # ``enqueue()`` and sent by the digest sweep.
    delivery: DeliveryMode = DeliveryMode.IMMEDIATE
    # IMMEDIATE only. Filename under email-templates/build/ (the runtime reads
    # the built HTML).
    email_template: str | None = None
    # IMMEDIATE only. Builds the email subject from the render context.
    subject: Callable[[dict], str] | None = None
    # IMMEDIATE only. Which context key dedups repeats (e.g. "session_id");
    # None disables dedup.
    dedup_scope: str | None = None
    # IMMEDIATE only. Types sharing a bucket share one per-user rate cap. A
    # type other people can trigger needs its own, or they could use up the
    # cap and silence the rest.
    throttle_bucket: str = "system"
    # DIGEST only. The topic's hooks for the digest sweep.
    digest: DigestTopic | None = None

    def __post_init__(self) -> None:
        if self.delivery is DeliveryMode.IMMEDIATE:
            if self.email_template is None or self.subject is None:
                raise ValueError(
                    f"Immediate notification type {self.label!r} needs "
                    "email_template and subject"
                )
        elif self.delivery is DeliveryMode.DIGEST:
            if self.digest is None:
                raise ValueError(
                    f"Digest notification type {self.label!r} needs a DigestTopic"
                )


# Bidi embeddings, overrides and isolates: they reorder the subject on screen.
_BIDI_CONTROLS = frozenset(
    chr(c) for c in (*range(0x202A, 0x202F), *range(0x2066, 0x206A))
)


def _subject_text(value: object) -> str:
    """Another user's text on one line, with no control characters."""
    return " ".join(
        "".join(
            " " if unicodedata.category(char) in ("Cc", "Zl", "Zp") else char
            for char in str(value)
            if char not in _BIDI_CONTROLS
        ).split()
    )


NOTIFICATION_CATALOG: dict[NotificationType, NotificationTypeMeta] = {
    NotificationType.SESSION_ERROR: NotificationTypeMeta(
        label="Session errors",
        description="Email me when one of my agent sessions ends with an error.",
        default_email_enabled=True,
        email_template="session_error.html",
        subject=lambda ctx: (
            f"{settings.PROJECT_NAME} — Session error on agent "
            f"{ctx.get('agent_name', 'your agent')}"
        ),
        dedup_scope="session_id",
    ),
    NotificationType.MODEL_DEPRECATED: NotificationTypeMeta(
        label="Deprecated AI models",
        description=(
            "Email me when one of my agent environments is configured to use "
            "an AI model that is deprecated or no longer available."
        ),
        default_email_enabled=True,
        email_template="model_deprecated.html",
        subject=lambda ctx: (
            f"{settings.PROJECT_NAME} — Update the AI model for "
            f"{ctx.get('instance_name', 'your environment')}"
        ),
        # Dedup on the environment so we don't re-notify for the same env within
        # the throttle window (only fires on transition into a warning state).
        dedup_scope="environment_id",
    ),
    NotificationType.PLUGIN_SYNC_FAILED: NotificationTypeMeta(
        label="Plugin install failures",
        description=(
            "Email me when one or more plugins fail to install in an agent "
            "environment (the environment still starts; the plugin is skipped)."
        ),
        default_email_enabled=True,
        email_template="plugin_sync_failed.html",
        subject=lambda ctx: (
            f"{settings.PROJECT_NAME} — Plugin install failed for "
            f"{ctx.get('instance_name', 'your environment')}"
        ),
        # Dedup on the environment so a flaky marketplace doesn't spam on every
        # start/rebuild within the throttle window.
        dedup_scope="environment_id",
    ),
    NotificationType.ENVIRONMENT_CRITICAL: NotificationTypeMeta(
        label="Environment needs attention",
        description=(
            "Email me when one of my agent environments starts but a setup step "
            "fails, or a scheduled run is skipped because the environment is "
            "unstable."
        ),
        default_email_enabled=True,
        email_template="environment_critical.html",
        subject=lambda ctx: (
            f"{settings.PROJECT_NAME} — Action needed for "
            f"{ctx.get('instance_name', 'your environment')}"
        ),
        # Single dedup scope shared by BOTH the setup-failure and cron-skip
        # paths: once the owner is told "this env needs attention," the
        # every-minute cron poll must not storm them (one 30-min TTL across both
        # causes — see the plan's "ONE type, TWO dedup scopes" decision).
        dedup_scope="environment_id",
    ),
    NotificationType.IMPROVEMENT_REQUESTS: NotificationTypeMeta(
        label="Improvement requests",
        description=(
            "Email me a digest when other people send improvement requests to "
            "my agents (session shares and API capability requests). Sent at "
            "most every ~20 minutes."
        ),
        default_email_enabled=True,
        delivery=DeliveryMode.DIGEST,
        digest=DigestTopic(
            section_order=10,
            filter_relevant=improvement_digest.filter_relevant,
            render_section=improvement_digest.render_section,
            subject=improvement_digest.subject,
        ),
    ),
    NotificationType.USER_MESSAGE: NotificationTypeMeta(
        label="Messages",
        description=(
            "Email me when another person sends me a message. The email names "
            "the sender and the title only."
        ),
        default_email_enabled=True,
        email_template="user_message.html",
        subject=lambda ctx: (
            f"{settings.PROJECT_NAME} — Message from "
            f"{_subject_text(ctx['sender_name'])}: {_subject_text(ctx['title'])}"
        ),
        dedup_scope="message_id",
        throttle_bucket="user_message",
    ),
}
