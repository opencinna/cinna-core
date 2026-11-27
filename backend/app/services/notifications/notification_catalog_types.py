"""Dependency-free types for the notification catalog's digest mode.

Kept apart from ``notification_catalog`` so a digest topic module (e.g.
``app.services.improvement.improvement_digest``) can import them without
importing the catalog, which itself imports every topic module at load time.
This module must import nothing from ``app.services``.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlmodel import Session as DBSession

    from app.models.notifications.pending_notification import PendingNotification


class DeliveryMode(str, Enum):
    """How a notification type reaches the user's inbox."""

    # Rendered and emailed when it happens (``SystemNotificationService.notify``).
    IMMEDIATE = "immediate"
    # Written to the outbox (``SystemNotificationService.enqueue``) and sent as
    # one section of the user's periodic digest email.
    DIGEST = "digest"


@dataclass(frozen=True)
class DigestItem:
    """One line of a digest group. Plain text: the template escapes it."""

    primary: str
    secondary: str | None = None
    body: str | None = None


@dataclass(frozen=True)
class DigestGroup:
    """Items sharing one heading and one call-to-action link."""

    heading: str
    link: str | None = None
    link_label: str | None = None
    items: list[DigestItem] = field(default_factory=list)


@dataclass(frozen=True)
class DigestSection:
    """A topic's section of the combined digest email."""

    title: str
    summary: str
    item_count: int
    groups: list[DigestGroup] = field(default_factory=list)


@dataclass(frozen=True)
class DigestTopic:
    """Hooks a digest-mode notification type supplies to the sweep.

    Hooks receive the sweep's session and must not commit.
    """

    # Sections render in ascending order in the combined email.
    section_order: int
    # Returns the rows still worth sending; every other row is dropped
    # ``not_relevant``.
    filter_relevant: Callable[
        ["DBSession", list["PendingNotification"]], list["PendingNotification"]
    ]
    # Builds the section from the rows ``filter_relevant`` kept.
    render_section: Callable[["DBSession", list["PendingNotification"]], DigestSection]
    # Email subject when this is the only section; the argument is the item count.
    subject: Callable[[int], str]
