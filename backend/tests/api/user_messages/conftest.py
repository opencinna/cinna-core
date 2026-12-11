"""User messages: two people who write to each other, and one who doesn't.

Their files land in the root conftest's ``user_message_storage_dir``.
"""
import pytest
from fastapi.testclient import TestClient

from tests.utils.user_message import Person, create_person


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
