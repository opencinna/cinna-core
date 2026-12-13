"""Agent files on Google Chat — delivered as link buttons (plan V5).

An agent that attaches files (``<cinna_attach>``) gets them materialised as
``FileUpload`` rows by the real streaming path. The channel then hangs one
``openLink`` button per file on the reply, through the adapter's two new verbs:
``attach_link_buttons`` (a separate ``accessoryWidgets`` patch on the message
the reply was written into) and ``send_link_buttons`` (a follow-up message when
there is nothing to patch). The adapter's wire bodies are unit-tested in
``tests/unit/test_google_chat_link_buttons.py``; what is asserted here is only
the orchestration: which verb is called, with which target and which buttons.

Both new verbs are mocked next to the four existing ones (same seam as
``server_channels_streaming_updates_test.py``).

Harness note: materialisation calls ``asyncio.run`` inside
``asyncio.to_thread``, so this module restores the real ``to_thread`` for that
one call, exactly as ``tests/api/agents/sessions/agents_message_attachments_test.py``.
"""
from contextlib import ExitStack
from itertools import count
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from app.services.server_channels.adapters.base import (
    ChannelReplaceResult,
    ChannelSendError,
)
from tests.stubs.agent_env_stub import StubAgentEnvConnector
from tests.stubs.email_stubs import StubIMAPConnector
from tests.stubs.environment_adapter_stub import EnvironmentTestAdapter
from tests.utils.agent import create_agent_via_api, set_router_trigger_prompt
from tests.utils.ai_credential import create_random_ai_credential
from tests.utils.background_tasks import drain_tasks
from tests.utils.email_channel import (
    IMAP_CONNECTOR_TARGET,
    build_raw_email,
    create_email_channel,
    poll_channel,
)
from tests.utils.mail_server import create_imap_server, create_smtp_server
from tests.utils.message import list_messages
from tests.utils.routing import refuse_to_classify
from tests.utils.server_channel import (
    GoogleChatJWTSigner,
    build_message_event,
    create_server_channel,
    list_turn_deliveries,
    post_webhook,
    replay_stream_completed,
)
from tests.utils.session import list_sessions
from tests.utils.user import create_random_user_with_headers, promote_to_developer
from tests.utils.utils import random_lower_string

_ADAPTER = "app.services.server_channels.adapters.google_chat.GoogleChatAdapter"
_BASE_ADAPTER = "app.services.server_channels.adapters.base.ChannelAdapter"
_STREAM_TARGET = "app.services.sessions.message_service.agent_env_connector"
_CLASSIFY_TARGET = "app.services.routing.agent_classifier.AgentClassifier.classify_answer"
_OUTBOUND = "app.services.server_channels.channel_outbound_service"
_TAIL_TARGET = (
    "app.services.server_channels.channel_outbound_service."
    "ChannelOutboundService._take_stream_tail"
)
_SECRETS = '{"client_email": "bot@test.iam.gserviceaccount.com", "private_key": "x"}'
_WS = "/app/workspace/files"


@pytest.fixture(autouse=True)
def patch_asyncio_to_thread():
    """Real ``to_thread`` for attachment materialisation only (see docstring)."""
    import asyncio as _real_asyncio

    _original = _real_asyncio.to_thread

    async def _selective(func, /, *args, **kwargs):
        if getattr(func, "__name__", "") == "_materialize_sync":
            return await _original(func, *args, **kwargs)
        return func(*args, **kwargs)

    with patch("asyncio.to_thread", _selective):
        yield


class _Chat:
    """The four reply verbs plus the two link-button verbs, mocked together."""

    def __init__(self) -> None:
        self._ids = count(1)
        self.send = AsyncMock(side_effect=self._next_id)
        self.update = AsyncMock(return_value=None)
        self.replace = AsyncMock(side_effect=self._replaced)
        self.delete = AsyncMock(return_value=None)
        self.attach = AsyncMock(return_value=None)
        self.send_links = AsyncMock(return_value="spaces/AAA/messages/links-1")

    def _next_id(self, *_a, **_k) -> str:
        return f"spaces/AAA/messages/m{next(self._ids)}"

    @staticmethod
    def _replaced(_channel, _thread_key, message_id, _text) -> ChannelReplaceResult:
        return ChannelReplaceResult(message_id=message_id, replaced=True)

    def apply(self, stack: ExitStack) -> "_Chat":
        stack.enter_context(patch(f"{_ADAPTER}.send_message", self.send))
        stack.enter_context(patch(f"{_ADAPTER}.update_message", self.update))
        stack.enter_context(patch(f"{_ADAPTER}.replace_message", self.replace))
        stack.enter_context(patch(f"{_ADAPTER}.delete_message", self.delete))
        stack.enter_context(patch(f"{_ADAPTER}.attach_link_buttons", self.attach))
        stack.enter_context(patch(f"{_ADAPTER}.send_link_buttons", self.send_links))
        return self

    @property
    def replaced(self) -> list[tuple[str, str]]:
        return [(c.args[2], c.args[3] or "") for c in self.replace.await_args_list]

    @property
    def attached(self) -> list[tuple[str, list]]:
        """(message the buttons hang on, buttons)."""
        return [(c.args[1], list(c.args[2])) for c in self.attach.await_args_list]

    @property
    def follow_ups(self) -> list[tuple[str, list]]:
        """(follow-up text, buttons)."""
        return [(c.args[2], list(c.args[3])) for c in self.send_links.await_args_list]


def _tags(*names: str) -> str:
    return "".join(f"<cinna_attach>{_WS}/{n}</cinna_attach>" for n in names)


def _workspace(patch_environment_adapter, *names: str) -> None:
    adapter = EnvironmentTestAdapter()
    adapter.workspace_files = {f"files/{n}": f"content of {n}".encode() for n in names}
    patch_environment_adapter.get_adapter = lambda env: adapter


def _sender_with_one_agent(client, superuser_headers):
    user, headers = create_random_user_with_headers(client)
    promote_to_developer(client, superuser_headers, user["id"])
    create_random_ai_credential(client, headers, set_default=True)
    agent = create_agent_via_api(
        client, headers, name=f"Files-{random_lower_string()[:6]}"
    )
    drain_tasks()
    set_router_trigger_prompt(client, headers, agent["id"], "Handle anything")
    return user, headers, agent


def _post(client, channel, signer, event, chat: _Chat, stub, *extra_patches):
    token = signer.token(audience=channel["config"]["project_number"])
    with ExitStack() as stack:
        # No relay: materialisation runs in a real thread on the shared test
        # connection, and the relay's flusher task would race it intermittently.
        stack.enter_context(patch.object(settings, "CHANNEL_STREAM_UPDATES_ENABLED", False))
        stack.enter_context(signer.patched())
        stack.enter_context(patch(_STREAM_TARGET, stub))
        stack.enter_context(patch(_CLASSIFY_TARGET, refuse_to_classify))
        for p in extra_patches:
            stack.enter_context(p)
        chat.apply(stack)
        resp = post_webhook(client, channel["webhook_token"], event, bearer_token=token)
        drain_tasks()
    return resp


def _channel(client, superuser_headers) -> dict:
    return create_server_channel(
        client, superuser_headers,
        auto_register_users=False, email_whitelist="*", secrets=_SECRETS,
    )


def _session_id(client, headers, agent_id) -> str:
    sessions = [s for s in list_sessions(client, headers) if s["agent_id"] == agent_id]
    assert len(sessions) == 1, sessions
    return sessions[0]["id"]


def _agent_files(client, headers, session_id) -> tuple[str, list[dict]]:
    """(agent message id, its agent_attachment files in event_seq order)."""
    msg = [m for m in list_messages(client, headers, session_id) if m["role"] == "agent"][-1]
    files = [f for f in msg.get("files", []) if f.get("source") == "agent_attachment"]
    return msg["id"], files


def _expected_url(file_id: str) -> str:
    return f"{settings.FRONTEND_HOST.rstrip('/')}/files/{file_id}"


def _run_turn(client, superuser_headers, patch_environment_adapter, tmp_path, *,
              text: str, names: list[str], chat: _Chat | None = None, extra=()):
    """One answered turn whose agent reply is ``text`` + attach tags."""
    _workspace(patch_environment_adapter, *names)
    user, headers, agent = _sender_with_one_agent(client, superuser_headers)
    channel = _channel(client, superuser_headers)
    signer = GoogleChatJWTSigner()
    chat = chat or _Chat()
    thread_key = f"spaces/AAA/threads/{random_lower_string()}"
    with patch.object(settings, "UPLOAD_BASE_PATH", str(tmp_path / "uploads")):
        resp = _post(
            client, channel, signer,
            build_message_event(
                thread_key=thread_key, text="make the files", sender_email=user["email"]
            ),
            chat,
            StubAgentEnvConnector(response_text=text + _tags(*names)),
            *extra,
        )
    assert resp.status_code == 200
    session_id = _session_id(client, headers, agent["id"])
    return channel, thread_key, user, headers, session_id, chat


def test_one_file_is_attached_as_a_button_to_the_message_holding_the_reply(
    client: TestClient, superuser_token_headers: dict[str, str],
    patch_environment_adapter, tmp_path,
) -> None:
    """Reply with one file: text lands in the notice, then one button on it."""
    channel, _tk, _u, headers, session_id, chat = _run_turn(
        client, superuser_token_headers, patch_environment_adapter, tmp_path,
        text="Here is the report. ", names=["report.pdf"],
    )
    _msg_id, files = _agent_files(client, headers, session_id)
    assert [f["filename"] for f in files] == ["report.pdf"]

    # ── Phase 1: the text went into the notice's slot, untouched ──────────
    assert len(chat.replaced) == 1, chat.replaced
    written_id, text = chat.replaced[0]
    assert "Here is the report." in text
    assert "cinna_attach" not in text

    # ── Phase 2: one attach on that very message, one button ──────────────
    assert len(chat.attached) == 1, chat.attached
    target, buttons = chat.attached[0]
    assert target == written_id
    assert [(b.label, b.url) for b in buttons] == [
        ("report.pdf", _expected_url(files[0]["id"]))
    ]
    # No follow-up message, no deletion.
    assert chat.send_links.await_count == 0
    assert chat.delete.await_count == 0


def test_three_files_become_three_buttons_in_event_seq_order(
    client: TestClient, superuser_token_headers: dict[str, str],
    patch_environment_adapter, tmp_path,
) -> None:
    names = ["c.csv", "a.pdf", "b.md"]  # deliberately not alphabetical
    _c, _tk, _u, headers, session_id, chat = _run_turn(
        client, superuser_token_headers, patch_environment_adapter, tmp_path,
        text="Three files. ", names=names,
    )
    _msg_id, files = _agent_files(client, headers, session_id)
    assert [f["filename"] for f in files] == names

    assert len(chat.attached) == 1
    _target, buttons = chat.attached[0]
    assert [b.label for b in buttons] == names
    assert [b.url for b in buttons] == [_expected_url(f["id"]) for f in files]


def test_more_than_ten_files_are_capped_at_ten_buttons(
    client: TestClient, superuser_token_headers: dict[str, str],
    patch_environment_adapter, tmp_path,
) -> None:
    """The materialisation cap is lifted for this one test to reach the cap."""
    names = [f"f{i:02d}.txt" for i in range(12)]
    with patch(
        "app.services.files.attachment_materialization_service."
        "MAX_ATTACHMENTS_PER_MESSAGE", 12,
    ):
        _c, _tk, _u, headers, session_id, chat = _run_turn(
            client, superuser_token_headers, patch_environment_adapter, tmp_path,
            text="Lots. ", names=names,
        )
    _msg_id, files = _agent_files(client, headers, session_id)
    assert len(files) > 10, "precondition: more files than buttons"
    assert len(chat.attached) == 1
    _target, buttons = chat.attached[0]
    assert [b.label for b in buttons] == [f["filename"] for f in files][:10]


def _assert_file_only_reply(chat: _Chat, files: list[dict]) -> None:
    assert [t for _, t in chat.replaced] == ["Attached: `a.pdf`, `b.csv`"], chat.replaced
    written_id = chat.replaced[0][0]
    assert chat.delete.await_count == 0, "the notice must not be deleted"
    assert len(chat.attached) == 1
    target, buttons = chat.attached[0]
    assert target == written_id
    assert [b.label for b in buttons] == ["a.pdf", "b.csv"]
    assert [b.url for b in buttons] == [_expected_url(f["id"]) for f in files]
    assert chat.send_links.await_count == 0


def test_a_file_only_reply_keeps_the_notice_and_names_the_files_in_it(
    client: TestClient, superuser_token_headers: dict[str, str],
    patch_environment_adapter, tmp_path,
) -> None:
    """The reply text is empty once the tags are stripped: ``Attached: …`` fills the slot.

    The stored message text is read as empty (``_agent_message_text`` patched):
    the end-to-end test below covers the unpatched flow.
    """
    with patch(f"{_OUTBOUND}._agent_message_text", return_value=""):
        _c, _tk, _u, headers, session_id, chat = _run_turn(
            client, superuser_token_headers, patch_environment_adapter, tmp_path,
            text="", names=["a.pdf", "b.csv"],
        )
    _msg_id, files = _agent_files(client, headers, session_id)
    assert [f["filename"] for f in files] == ["a.pdf", "b.csv"]
    _assert_file_only_reply(chat, files)


def test_a_file_only_reply_end_to_end_without_patching_the_stored_text(
    client: TestClient, superuser_token_headers: dict[str, str],
    patch_environment_adapter, tmp_path,
) -> None:
    _c, _tk, _u, headers, session_id, chat = _run_turn(
        client, superuser_token_headers, patch_environment_adapter, tmp_path,
        text="", names=["a.pdf", "b.csv"],
    )
    _msg_id, files = _agent_files(client, headers, session_id)
    _assert_file_only_reply(chat, files)


def test_a_reply_the_relay_already_delivered_gets_one_follow_up_with_the_buttons(
    client: TestClient, superuser_token_headers: dict[str, str],
    patch_environment_adapter, tmp_path,
) -> None:
    """Relay delivered everything (empty tail): nothing to patch, so one post."""
    with patch(_TAIL_TARGET, AsyncMock(return_value="")):
        _c, _tk, _u, headers, session_id, chat = _run_turn(
            client, superuser_token_headers, patch_environment_adapter, tmp_path,
            text="Done. ", names=["a.pdf", "b.csv"],
        )
    _msg_id, files = _agent_files(client, headers, session_id)
    assert chat.attach.await_count == 0
    assert len(chat.follow_ups) == 1, chat.follow_ups
    text, buttons = chat.follow_ups[0]
    assert text == "Attached: `a.pdf`, `b.csv`"
    assert [b.url for b in buttons] == [_expected_url(f["id"]) for f in files]


def test_a_failed_attach_falls_back_to_a_follow_up_and_the_delivery_still_counts(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session,
    patch_environment_adapter, tmp_path,
) -> None:
    chat = _Chat()
    chat.attach = AsyncMock(side_effect=ChannelSendError("accessoryWidgets refused"))
    channel, thread_key, _u, headers, session_id, chat = _run_turn(
        client, superuser_token_headers, patch_environment_adapter, tmp_path,
        text="Report. ", names=["a.pdf"], chat=chat,
    )
    _msg_id, files = _agent_files(client, headers, session_id)

    assert chat.attach.await_count == 1
    assert len(chat.follow_ups) == 1, chat.follow_ups
    text, buttons = chat.follow_ups[0]
    assert text == "Attached: `a.pdf`"
    assert [b.url for b in buttons] == [_expected_url(files[0]["id"])]
    # The reply itself was delivered and recorded as a success.
    assert [(r.role, r.status) for r in list_turn_deliveries(db, channel["id"], thread_key)] == [
        ("final", "delivered")
    ]


def test_a_duplicate_stream_completed_does_not_attach_a_second_time(
    client: TestClient, superuser_token_headers: dict[str, str],
    patch_environment_adapter, tmp_path,
) -> None:
    _c, _tk, _u, headers, session_id, chat = _run_turn(
        client, superuser_token_headers, patch_environment_adapter, tmp_path,
        text="Report. ", names=["a.pdf"],
    )
    assert len(chat.attached) == 1
    message_id, _files = _agent_files(client, headers, session_id)

    replay = _Chat()
    with ExitStack() as stack:
        replay.apply(stack)
        replay_stream_completed(session_id, message_id)
    assert replay.attach.await_count == 0
    assert replay.send_links.await_count == 0
    assert replay.replace.await_count == 0


def test_an_email_reply_with_a_file_makes_no_link_button_calls(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session,
    patch_environment_adapter, tmp_path,
) -> None:
    """D6: email does not advertise link buttons, so its replies are unchanged."""
    _workspace(patch_environment_adapter, "a.pdf")
    imap = create_imap_server(client, superuser_token_headers)
    smtp = create_smtp_server(client, superuser_token_headers)
    mailbox = "support@corp.example"
    create_email_channel(
        client, superuser_token_headers,
        incoming_server_id=imap["id"], outgoing_server_id=smtp["id"],
        incoming_mailbox=mailbox, email_whitelist="*",
    )
    user, headers, agent = _sender_with_one_agent(client, superuser_token_headers)
    raw = build_raw_email(
        message_id=f"<{random_lower_string()}@sender.example>",
        sender=user["email"], to=mailbox, subject="Report please", body="make a report",
    )
    stub = StubAgentEnvConnector(response_text="Attached. " + _tags("a.pdf"))
    chat = _Chat()
    with ExitStack() as stack:
        stack.enter_context(patch.object(settings, "UPLOAD_BASE_PATH", str(tmp_path / "uploads")))
        stack.enter_context(patch(IMAP_CONNECTOR_TARGET, StubIMAPConnector(emails=[raw])))
        stack.enter_context(patch(_STREAM_TARGET, stub))
        base_attach = stack.enter_context(
            patch(f"{_BASE_ADAPTER}.attach_link_buttons", AsyncMock())
        )
        base_send = stack.enter_context(
            patch(f"{_BASE_ADAPTER}.send_link_buttons", AsyncMock())
        )
        chat.apply(stack)
        assert poll_channel(db) == 1
        drain_tasks()

    session_id = _session_id(client, headers, agent["id"])
    _msg_id, files = _agent_files(client, headers, session_id)
    assert [f["filename"] for f in files] == ["a.pdf"], "precondition: a file was attached"
    for mock in (base_attach, base_send, chat.attach, chat.send_links):
        assert mock.await_count == 0
