"""
Unit tests for the engine session protocol marker (core-engine-upgrade plan §1).

``session_metadata["external_session_protocol"] = "acp"`` marks a stored
``external_session_id`` as an OpenCode 2 (ACP) session that env-core may
``session/load``; absent means an id from before the upgrade (or a Claude Code
id). Covered here:

- ``SessionService.set_external_session_id``: the marker always describes the
  stored id — set with a protocol, dropped when an id is set without one, and
  cleared with the id;
- ``message_service._event_session_protocol``: only ``metadata.session_protocol
  == "acp"`` counts;
- the env-core payload always carries ``session_protocol`` and env-core's
  ``ChatRequest`` accepts a payload without it (an old backend).

The stream end to end (capture, reset, payload on the next turn) is covered in
``tests/api/agents/sessions/agents_engine_session_protocol_test.py``.

Run: docker compose exec backend python -m pytest tests/unit/test_session_protocol_marker.py -q
"""

import asyncio
import uuid
from unittest.mock import MagicMock, patch

import pytest

from app.models import Session as ChatSession
from app.services.sessions.message_service import MessageService, _event_session_protocol
from app.services.sessions.session_service import SessionService


def _chat_session(metadata: dict | None = None) -> ChatSession:
    return ChatSession(id=uuid.uuid4(), agent_id=uuid.uuid4(), session_metadata=dict(metadata or {}))


class TestSetExternalSessionId:
    def test_setting_with_acp_stores_the_marker(self):
        session = _chat_session()

        SessionService.set_external_session_id(MagicMock(), session, "ses_1", sdk_type="opencode", session_protocol="acp")

        assert session.session_metadata == {
            "external_session_id": "ses_1", "sdk_type": "opencode", "external_session_protocol": "acp",
        }

    def test_setting_without_a_protocol_drops_a_previous_marker(self):
        session = _chat_session({"external_session_id": "ses_1", "external_session_protocol": "acp"})

        SessionService.set_external_session_id(MagicMock(), session, "ses_2")

        assert session.session_metadata == {"external_session_id": "ses_2"}

    def test_clearing_the_id_clears_the_marker(self):
        session = _chat_session({
            "external_session_id": "ses_1", "sdk_type": "opencode",
            "external_session_protocol": "acp", "other": 1,
        })

        SessionService.set_external_session_id(MagicMock(), session, None)

        assert session.session_metadata == {"other": 1}

    def test_the_change_is_committed(self):
        db, session = MagicMock(), _chat_session()

        SessionService.set_external_session_id(db, session, "ses_1", session_protocol="acp")

        db.add.assert_called_with(session)
        db.commit.assert_called()


class TestEventSessionProtocol:
    @pytest.mark.parametrize("event,expected", [
        ({"type": "assistant", "session_id": "s", "metadata": {"session_protocol": "acp"}}, "acp"),
        ({"type": "assistant", "session_id": "s", "metadata": {}}, None),
        ({"type": "assistant", "session_id": "s"}, None),
        ({"type": "assistant", "session_id": "s", "metadata": None}, None),
        # Anything but the literal "acp" is not the marker.
        ({"type": "assistant", "session_id": "s", "metadata": {"session_protocol": "ACP"}}, None),
        ({"type": "assistant", "session_id": "s", "metadata": {"session_protocol": "http"}}, None),
    ])
    def test_only_acp_counts(self, event, expected):
        assert _event_session_protocol(event) == expected


class _RecordingConnector:
    def __init__(self):
        self.payloads: list[dict] = []

    async def stream_chat(self, base_url, auth_headers, payload):
        self.payloads.append(payload)
        yield {"type": "done"}


class TestPayload:
    def _payload(self, **kwargs) -> dict:
        connector = _RecordingConnector()

        async def _go():
            with patch("app.services.sessions.message_service.agent_env_connector", connector):
                async for _ in MessageService.send_message_to_environment_stream(
                    base_url="http://env", auth_headers={}, user_message="hi", mode="conversation", **kwargs,
                ):
                    pass

        asyncio.run(_go())
        return connector.payloads[0]

    def test_marker_is_sent_next_to_the_id(self):
        payload = self._payload(external_session_id="ses_1", session_protocol="acp")

        assert payload["session_id"] == "ses_1"
        assert payload["session_protocol"] == "acp"

    def test_key_is_present_without_a_marker(self):
        payload = self._payload(external_session_id="ses_1")

        assert "session_protocol" in payload
        assert payload["session_protocol"] is None


class TestEnvCoreChatRequest:
    def test_old_backend_payload_parses_without_the_field(self):
        from core.server.models import ChatRequest

        assert ChatRequest(message="hi", session_id="ses_1").session_protocol is None
        assert ChatRequest(message="hi", session_id="ses_1", session_protocol="acp").session_protocol == "acp"
