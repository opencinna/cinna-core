"""Who may open a file behind a Google Chat link button (plan V5, rule R1).

The button opens ``/files/{id}`` in the SPA, which calls ``GET /api/v1/files/{id}``
and then ``/files/{id}/download``. In an identity-routed turn the asker owns
neither the session nor the file the agent attached, so
``FileService.check_download_permission`` has one extra rule: the user a
``ChannelThreadBinding`` belongs to may open files the agent attached
(``source == "agent_attachment"``) in that binding's session, and nothing else
in it. This is the HR story from ``server_channels_identity_routing_test.py``
with an agent that attaches a file.

Placed in this domain rather than ``tests/api/files/`` because the scenario
needs the channel pipeline fixtures of this directory's ``conftest.py``.
"""
import io
import uuid
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from tests.stubs.agent_env_stub import StubAgentEnvConnector
from tests.stubs.environment_adapter_stub import EnvironmentTestAdapter
from tests.utils.agent import create_agent_via_api
from tests.utils.ai_credential import create_random_ai_credential
from tests.utils.background_tasks import drain_tasks
from tests.utils.guest_share import guest_headers, setup_guest_share_agent
from tests.utils.identity import share_identity_agent
from tests.utils.message import list_messages
from tests.utils.routing import post_channel_message
from tests.utils.server_channel import (
    GoogleChatJWTSigner,
    build_message_event,
    create_server_channel,
)
from tests.utils.session import list_sessions
from tests.utils.user import create_random_user_with_headers, promote_to_developer
from tests.utils.user_channel import update_my_channel
from tests.utils.utils import random_lower_string

API = settings.API_V1_STR
_STREAM_TARGET = "app.services.sessions.message_service.agent_env_connector"
_SEND_TARGET = "app.services.server_channels.adapters.google_chat.GoogleChatAdapter.send_message"
_ATTACH = "<cinna_attach>/app/workspace/files/report.pdf</cinna_attach>"
_PUBLIC_KEYS = {
    "id", "filename", "file_size", "mime_type", "status", "uploaded_at", "source",
}


@pytest.fixture(autouse=True)
def patch_asyncio_to_thread():
    """Real ``to_thread`` for attachment materialisation only."""
    import asyncio as _real_asyncio

    _original = _real_asyncio.to_thread

    async def _selective(func, /, *args, **kwargs):
        if getattr(func, "__name__", "") == "_materialize_sync":
            return await _original(func, *args, **kwargs)
        return func(*args, **kwargs)

    with patch("asyncio.to_thread", _selective):
        yield


def _get(client, headers, file_id):
    return client.get(f"{API}/files/{file_id}", headers=headers)


def _download(client, headers, file_id):
    return client.get(f"{API}/files/{file_id}/download", headers=headers)


def test_an_asker_opens_only_the_files_the_agent_attached_in_their_own_thread(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
    tmp_path,
) -> None:
    """
      1. HR shares an agent with a sender who owns nothing; the sender asks in
         Chat and the agent attaches ``report.pdf``.
      2. HR (the session owner) also uploads a file into that session.
      3. Owner: 200 on both files, metadata and download.
      4. The asker: 200 on the agent attachment (metadata and download),
         404 on HR's upload (metadata and download).
      5. A stranger, an unknown id and an anonymous caller get nothing.
    """
    adapter = EnvironmentTestAdapter()
    adapter.workspace_files = {"files/report.pdf": b"%PDF-1.4 agent report"}
    patch_environment_adapter.get_adapter = lambda env: adapter

    # ── Phase 1: the HR story, with an attaching agent ────────────────────
    owner, owner_h = create_random_user_with_headers(client)
    promote_to_developer(client, superuser_token_headers, owner["id"])
    create_random_ai_credential(client, owner_h, set_default=True)
    agent = create_agent_via_api(client, owner_h, name=f"HR-{random_lower_string()[:6]}")
    drain_tasks()
    sender, sender_h = create_random_user_with_headers(client)
    channel = create_server_channel(
        client, superuser_token_headers, auto_register_users=False, email_whitelist="*"
    )
    share_identity_agent(
        client, owner_h, sender_h,
        agent_id=agent["id"], target_user_id=sender["id"], owner_id=owner["id"],
        trigger_prompt="Answer questions about time off and HR policy.",
        prompt_examples="what is my time-off status",
    )
    row = update_my_channel(client, sender_h, channel["id"], allow_identity_routing=True)
    assert row["allow_identity_routing"] is True

    with ExitStack() as stack:
        stack.enter_context(patch.object(settings, "UPLOAD_BASE_PATH", str(tmp_path / "uploads")))
        stack.enter_context(patch.object(settings, "CHANNEL_STREAM_UPDATES_ENABLED", False))
        resp, _send = post_channel_message(
            client, channel, GoogleChatJWTSigner(),
            build_message_event(
                thread_key=f"spaces/AAA/threads/{random_lower_string()}",
                text="ask HR what is my time-off status?",
                sender_email=sender["email"],
            ),
            stream_stub=StubAgentEnvConnector(response_text="Here you go. " + _ATTACH),
        )
        assert resp.status_code == 200

        sessions = [s for s in list_sessions(client, owner_h) if s["agent_id"] == agent["id"]]
        assert len(sessions) == 1, sessions
        session_id = sessions[0]["id"]
        agent_msg = [m for m in list_messages(client, owner_h, session_id) if m["role"] == "agent"][-1]
        attached = [f for f in agent_msg["files"] if f["source"] == "agent_attachment"]
        assert [f["filename"] for f in attached] == ["report.pdf"]
        attachment_id = attached[0]["id"]

        # ── Phase 2: HR adds an upload of their own to the same session ────
        up = client.post(
            f"{API}/files/upload", headers=owner_h,
            files={"file": ("private.txt", io.BytesIO(b"hr only"), "text/plain")},
        )
        assert up.status_code == 200, up.text
        upload_id = up.json()["id"]
        with patch(_STREAM_TARGET, StubAgentEnvConnector(response_text="noted")), patch(
            _SEND_TARGET, AsyncMock(return_value="spaces/AAA/messages/x")
        ):
            r = client.post(
                f"{API}/sessions/{session_id}/messages/stream", headers=owner_h,
                json={"content": "see attached", "file_ids": [upload_id]},
            )
            assert r.status_code == 200, r.text
            drain_tasks()
        hr_msgs = [m for m in list_messages(client, owner_h, session_id) if m["role"] == "user"]
        sources = {f["id"]: f["source"] for m in hr_msgs for f in m.get("files", [])}
        assert sources.get(upload_id) == "user_upload", sources

        # ── Phase 3: the owner opens both ─────────────────────────────────
        for fid in (attachment_id, upload_id):
            meta = _get(client, owner_h, fid)
            assert meta.status_code == 200, meta.text
            assert set(meta.json()) == _PUBLIC_KEYS
            assert _download(client, owner_h, fid).status_code == 200
        body = _get(client, owner_h, attachment_id).json()
        assert body["filename"] == "report.pdf"
        assert body["mime_type"] == "application/pdf"
        assert body["source"] == "agent_attachment"

        # ── Phase 4: the asker gets the agent's file and nothing else ─────
        meta = _get(client, sender_h, attachment_id)
        assert meta.status_code == 200, meta.text
        assert meta.json()["id"] == attachment_id
        assert _download(client, sender_h, attachment_id).status_code == 200

        denied = _get(client, sender_h, upload_id)
        assert denied.status_code == 404
        assert denied.json()["detail"] == "File not found"
        assert _download(client, sender_h, upload_id).status_code == 403

        # ── Phase 5: nobody else, nothing anonymous ───────────────────────
        _stranger, stranger_h = create_random_user_with_headers(client)
        for fid in (attachment_id, upload_id):
            assert _get(client, stranger_h, fid).status_code == 404
            assert _download(client, stranger_h, fid).status_code == 403
        assert _get(client, owner_h, uuid.uuid4()).status_code == 404
        assert client.get(f"{API}/files/{attachment_id}").status_code == 401


def test_the_asker_rule_is_off_for_a_guest_share_caller(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
    tmp_path,
) -> None:
    """A guest acts as the share owner; it must not inherit the asker's rights.

    The identity-routed asker (sender) also owns an agent with a guest share.
    The agent-attached file in the HR session opens with the sender's JWT but
    not with that guest's token (route passes ``include_channel_asker=False``).
    """
    adapter = EnvironmentTestAdapter()
    adapter.workspace_files = {"files/report.pdf": b"%PDF-1.4 agent report"}
    patch_environment_adapter.get_adapter = lambda env: adapter

    owner, owner_h = create_random_user_with_headers(client)
    promote_to_developer(client, superuser_token_headers, owner["id"])
    create_random_ai_credential(client, owner_h, set_default=True)
    agent = create_agent_via_api(client, owner_h, name=f"HR-{random_lower_string()[:6]}")
    drain_tasks()
    sender, sender_h = create_random_user_with_headers(client)
    channel = create_server_channel(
        client, superuser_token_headers, auto_register_users=False, email_whitelist="*"
    )
    share_identity_agent(
        client, owner_h, sender_h,
        agent_id=agent["id"], target_user_id=sender["id"], owner_id=owner["id"],
        trigger_prompt="Answer questions about time off and HR policy.",
        prompt_examples="what is my time-off status",
    )
    update_my_channel(client, sender_h, channel["id"], allow_identity_routing=True)

    promote_to_developer(client, superuser_token_headers, sender["id"])
    create_random_ai_credential(client, sender_h, set_default=True)
    _guest_agent, share = setup_guest_share_agent(client, sender_h, name="Guest Agent")
    guest_h = guest_headers(client, share["token"], share.get("security_code"))

    with ExitStack() as stack:
        stack.enter_context(patch.object(settings, "UPLOAD_BASE_PATH", str(tmp_path / "uploads")))
        stack.enter_context(patch.object(settings, "CHANNEL_STREAM_UPDATES_ENABLED", False))
        resp, _send = post_channel_message(
            client, channel, GoogleChatJWTSigner(),
            build_message_event(
                thread_key=f"spaces/AAA/threads/{random_lower_string()}",
                text="ask HR what is my time-off status?",
                sender_email=sender["email"],
            ),
            stream_stub=StubAgentEnvConnector(response_text="Here you go. " + _ATTACH),
        )
        assert resp.status_code == 200
        session_id = [s for s in list_sessions(client, owner_h) if s["agent_id"] == agent["id"]][0]["id"]
        agent_msg = [m for m in list_messages(client, owner_h, session_id) if m["role"] == "agent"][-1]
        attachment_id = [f for f in agent_msg["files"] if f["source"] == "agent_attachment"][0]["id"]
        assert _download(client, guest_h, attachment_id).status_code == 403
        assert _download(client, sender_h, attachment_id).status_code == 200
