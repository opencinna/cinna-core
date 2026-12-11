"""User messages: two people who write to each other, and one who doesn't.

Their files land in the root conftest's ``user_message_storage_dir``.
"""
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from tests.utils.fixtures import (
    patched_background_tasks,
    patched_create_sessions,
    patched_external_services,
)
from tests.utils.user_message import Person, create_person


@pytest.fixture(autouse=True)
def patch_notifications(db: Session):
    """A send emits events and emails the recipient: keep both inside the test.

    The email waits in the background task collector (``drain_tasks()``).
    """
    with (
        patched_create_sessions(db),
        patched_background_tasks(),
        patched_external_services(),
    ):
        yield


@pytest.fixture
def alice(client: TestClient) -> Person:
    return create_person(client)


@pytest.fixture
def bob(client: TestClient) -> Person:
    return create_person(client)


@pytest.fixture
def carol(client: TestClient) -> Person:
    """Not part of any message between Alice and Bob."""
    return create_person(client)
