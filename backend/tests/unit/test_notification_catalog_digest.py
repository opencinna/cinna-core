"""Catalog invariants for digest-mode notification types (pure, no DB)."""
from pathlib import Path

import pytest

from app.services.notifications.notification_catalog import (
    NOTIFICATION_CATALOG,
    DeliveryMode,
    NotificationType,
    NotificationTypeMeta,
)

BUILD_DIR = Path(__file__).resolve().parents[2] / "app" / "email-templates" / "build"


def test_improvement_requests_is_a_digest_type_on_by_default() -> None:
    meta = NOTIFICATION_CATALOG[NotificationType.IMPROVEMENT_REQUESTS]
    assert meta.delivery is DeliveryMode.DIGEST
    assert meta.default_email_enabled is True


def test_digest_entries_have_digest_hooks_and_no_immediate_template() -> None:
    digest = [m for m in NOTIFICATION_CATALOG.values() if m.delivery is DeliveryMode.DIGEST]
    assert digest
    for meta in digest:
        assert meta.digest is not None
        assert meta.email_template is None


def test_immediate_entries_have_an_existing_built_template() -> None:
    immediate = [m for m in NOTIFICATION_CATALOG.values() if m.delivery is DeliveryMode.IMMEDIATE]
    assert immediate
    for meta in immediate:
        assert meta.email_template is not None
        assert meta.subject is not None
        assert (BUILD_DIR / meta.email_template).is_file(), meta.email_template


def test_digest_template_is_built() -> None:
    assert (BUILD_DIR / "notification_digest.html").is_file()


def test_invalid_metadata_raises_value_error() -> None:
    with pytest.raises(ValueError):
        NotificationTypeMeta(label="x", description="x", default_email_enabled=True)
    with pytest.raises(ValueError):
        NotificationTypeMeta(
            label="x",
            description="x",
            default_email_enabled=True,
            delivery=DeliveryMode.DIGEST,
        )
