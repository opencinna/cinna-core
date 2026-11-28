"""Test utilities for ``file`` (secret file) credentials.

Helpers build ``credential_data`` for a file credential and create/replace one
through the public credential routes. The per-file limit is 1 MiB decoded and the
per-agent total is 10 MiB (10,485,760 bytes).
"""
import base64
import hashlib

from fastapi.testclient import TestClient

from app.core.config import settings
from tests.utils.utils import random_lower_string

MAX_FILE_BYTES = 1_048_576
MAX_TOTAL_BYTES = 10_485_760


def file_data(
    content: bytes = b"top secret\n",
    filename: str = "secret.txt",
    mime_type: str | None = None,
    **extra,
) -> dict:
    """``credential_data`` for a file credential carrying ``content``."""
    data = {
        "filename": filename,
        "content_base64": base64.b64encode(content).decode("ascii"),
    }
    if mime_type is not None:
        data["mime_type"] = mime_type
    data.update(extra)
    return data


def sha256_hex(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def post_file_credential(
    client: TestClient,
    token_headers: dict[str, str],
    credential_data: dict | None,
    name: str | None = None,
):
    """POST /credentials/ for a ``file`` credential; returns the raw response."""
    return client.post(
        f"{settings.API_V1_STR}/credentials/",
        headers=token_headers,
        json={
            "name": name or f"file-cred-{random_lower_string()[:10]}",
            "type": "file",
            "credential_data": credential_data,
        },
    )


def create_file_credential(
    client: TestClient,
    token_headers: dict[str, str],
    content: bytes = b"top secret\n",
    filename: str = "secret.txt",
    name: str | None = None,
    mime_type: str | None = None,
) -> dict:
    """Create a complete ``file`` credential via the API and return it."""
    r = post_file_credential(
        client, token_headers, file_data(content, filename, mime_type), name=name
    )
    assert r.status_code == 200, r.text
    return r.json()


def put_credential(
    client: TestClient,
    token_headers: dict[str, str],
    credential_id: str,
    **fields,
):
    """PUT /credentials/{id}; returns the raw response (no status assertion)."""
    return client.put(
        f"{settings.API_V1_STR}/credentials/{credential_id}",
        headers=token_headers,
        json=fields,
    )


def get_file_with_data(
    client: TestClient, token_headers: dict[str, str], credential_id: str
) -> dict:
    """GET /credentials/{id}/with-data; returns the stored ``credential_data``."""
    r = client.get(
        f"{settings.API_V1_STR}/credentials/{credential_id}/with-data",
        headers=token_headers,
    )
    assert r.status_code == 200, r.text
    return r.json()["credential_data"]


def attach_credential(
    client: TestClient,
    token_headers: dict[str, str],
    agent_id: str,
    credential_id: str,
):
    """POST /agents/{id}/credentials; returns the raw response."""
    return client.post(
        f"{settings.API_V1_STR}/agents/{agent_id}/credentials",
        headers=token_headers,
        json={"credential_id": credential_id},
    )


def publish_public_bundle_with_file_credential(
    client: TestClient, publisher_headers: dict[str, str]
) -> dict:
    """Publisher agent with one linked `file` credential → public bundle.

    Returns the publisher agent's fresh row (``bundle_id`` / ``bundle_uuid``).
    Installers get an empty `file` placeholder (file is force-private).
    """
    from tests.utils.agent import create_agent_via_api
    from tests.utils.bundle import make_bundle_public, publish_bundle

    publisher = create_agent_via_api(client, publisher_headers, name="File-Publisher")
    cred = create_file_credential(client, publisher_headers, content=b"publisher secret")
    r = attach_credential(client, publisher_headers, publisher["id"], cred["id"])
    assert r.status_code == 200, r.text
    fresh = publish_bundle(client, publisher_headers, publisher["id"])
    make_bundle_public(client, publisher_headers, fresh["bundle_uuid"])
    return fresh


def file_placeholder_of(
    client: TestClient, headers: dict[str, str], agent_id: str
) -> dict:
    """The one `file` placeholder listed by GET /agents/{id}/setup-credentials."""
    r = client.get(
        f"{settings.API_V1_STR}/agents/{agent_id}/setup-credentials", headers=headers
    )
    assert r.status_code == 200, r.text
    placeholders = [c for c in r.json() if c["type"] == "file"]
    assert len(placeholders) == 1, r.json()
    return placeholders[0]
