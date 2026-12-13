"""Link-button verbs of ``GoogleChatAdapter`` and the button builder (V5).

The HTTP client is faked, so what is asserted is the exact request: the
``accessoryWidgets`` body, the ``updateMask`` and the create payload. The
orchestration (which verb, which target) is covered end to end in
``tests/api/server_channels/server_channels_file_links_test.py``.
"""
import logging
import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.core.config import settings
from app.services.server_channels.adapters.base import (
    ChannelLinkButton,
    ChannelReplyTarget,
)
from app.services.server_channels.adapters.google_chat import GoogleChatAdapter
from app.services.server_channels.channel_outbound_service import ChannelOutboundService

_THREAD = "spaces/AAA/threads/BBB"
_MESSAGE = "spaces/AAA/messages/m-1"
_URL = "https://app.example/files/abc"
_MD_CHANNEL = SimpleNamespace(config={})
_CHAT_CHANNEL = SimpleNamespace(config={"markup_syntax": "chat"})


class _Resp:
    status_code = 200

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return {"name": "spaces/AAA/messages/new-1"}


class _Client:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def request(self, method, url, *, params=None, json=None, headers=None):
        self.calls.append({"method": method, "url": url, "params": params, "json": json})
        return _Resp()

    async def __aenter__(self) -> "_Client":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _transport(adapter: GoogleChatAdapter, client: _Client) -> ExitStack:
    stack = ExitStack()
    stack.enter_context(
        patch.object(GoogleChatAdapter, "_load_credentials", staticmethod(lambda ch: {}))
    )
    stack.enter_context(
        patch.object(adapter, "_mint_access_token", AsyncMock(return_value="tok"))
    )
    stack.enter_context(
        patch(
            "app.services.server_channels.adapters.google_chat.httpx.AsyncClient",
            lambda **kw: client,
        )
    )
    return stack


def _widget_buttons(widgets: list[dict]) -> list[dict]:
    assert len(widgets) == 1
    return widgets[0]["buttonList"]["buttons"]


def test_the_adapter_advertises_link_buttons() -> None:
    assert GoogleChatAdapter().capabilities.supports_link_buttons is True


def test_accessory_widgets_shape_and_label_clamp() -> None:
    long_name = "x" * 60 + ".pdf"
    widgets = GoogleChatAdapter._accessory_widgets(
        [ChannelLinkButton("a.pdf", _URL), ChannelLinkButton(long_name, _URL + "2")]
    )
    buttons = _widget_buttons(widgets)
    assert buttons[0] == {
        "text": "a.pdf",
        "icon": {"materialIcon": {"name": "download"}},
        "onClick": {"openLink": {"url": _URL}},
    }
    assert len(buttons[1]["text"]) == 40
    assert buttons[1]["text"].endswith("…")
    assert buttons[1]["onClick"]["openLink"]["url"] == _URL + "2"


def test_button_urls_point_at_the_spa_files_page_and_extra_files_are_dropped(caplog) -> None:
    files = [SimpleNamespace(id=uuid.uuid4(), filename=f"f{i}.txt") for i in range(12)]
    with patch.object(settings, "FRONTEND_HOST", "https://spa.example/"):
        with caplog.at_level(
            logging.WARNING,
            logger="app.services.server_channels.channel_outbound_service",
        ):
            buttons = ChannelOutboundService._file_link_buttons(files)
    assert len(buttons) == 10
    assert [b.label for b in buttons] == [f.filename for f in files[:10]]
    assert buttons[0].url == f"https://spa.example/files/{files[0].id}"
    assert "2 agent file(s) over the 10-button cap" in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("channel", [_MD_CHANNEL, _CHAT_CHANNEL], ids=["markdown", "chat"])
async def test_attach_link_buttons_patches_only_accessory_widgets(channel) -> None:
    adapter = GoogleChatAdapter()
    client = _Client()
    with _transport(adapter, client):
        await adapter.attach_link_buttons(
            channel, _MESSAGE, [ChannelLinkButton("a.pdf", _URL)]
        )
    assert len(client.calls) == 1
    call = client.calls[0]
    assert call["method"] == "PATCH"
    assert call["url"].endswith(_MESSAGE)
    assert call["params"] == {"updateMask": "accessoryWidgets"}
    assert set(call["json"]) == {"accessoryWidgets"}
    assert _widget_buttons(call["json"]["accessoryWidgets"])[0]["text"] == "a.pdf"


@pytest.mark.anyio
async def test_send_link_buttons_is_one_create_with_text_syntax_thread_and_widgets() -> None:
    adapter = GoogleChatAdapter()
    client = _Client()
    target = ChannelReplyTarget(
        conversation_key="spaces/AAA",
        thread_key=_THREAD,
        mode="thread_reply",
        asker_external_id=None,
    )
    with _transport(adapter, client):
        created = await adapter.send_link_buttons(
            _MD_CHANNEL, target, "Attached: a.pdf", [ChannelLinkButton("a.pdf", _URL)]
        )
    assert created == "spaces/AAA/messages/new-1"
    assert len(client.calls) == 1
    call = client.calls[0]
    assert call["method"] == "POST"
    body = call["json"]
    assert body["text"] == "Attached: a.pdf"
    assert body["markupSyntax"] == "MARKUP_SYNTAX_MARKDOWN"
    assert body["thread"] == {"name": _THREAD}
    assert _widget_buttons(body["accessoryWidgets"])[0]["onClick"]["openLink"]["url"] == _URL
    assert call["params"] == {"messageReplyOption": "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"}


@pytest.mark.anyio
async def test_send_link_buttons_in_chat_mode_sends_the_chat_syntax() -> None:
    adapter = GoogleChatAdapter()
    client = _Client()
    with _transport(adapter, client):
        await adapter.send_link_buttons(
            _CHAT_CHANNEL, _THREAD, "Attached: a.pdf", [ChannelLinkButton("a.pdf", _URL)]
        )
    assert client.calls[0]["json"]["markupSyntax"] == "MARKUP_SYNTAX_CHAT"
    assert "accessoryWidgets" in client.calls[0]["json"]


@pytest.mark.anyio
@pytest.mark.parametrize("channel", [_MD_CHANNEL, _CHAT_CHANNEL], ids=["markdown", "chat"])
async def test_the_follow_up_does_not_ping_the_asker_again(channel) -> None:
    adapter = GoogleChatAdapter()
    client = _Client()
    target = ChannelReplyTarget(
        conversation_key="spaces/AAA",
        thread_key=_THREAD,
        mode="thread_reply",
        asker_external_id="users/123",
    )
    with _transport(adapter, client):
        await adapter.send_link_buttons(
            channel, target, "Attached: a.pdf", [ChannelLinkButton("a.pdf", _URL)]
        )
    sent = client.calls[0]["json"]
    assert sent["text"] == "Attached: a.pdf"
    assert "users/123" not in sent["text"]
    assert sent["thread"] == {"name": _THREAD}


def test_attached_text_shows_names_literally_under_markdown() -> None:
    files = [
        SimpleNamespace(filename="__init__.py"),
        SimpleNamespace(filename="*draft*.md"),
        SimpleNamespace(filename="we`ird.txt"),
    ]
    assert ChannelOutboundService._attached_text(files) == (
        "Attached: `__init__.py`, `*draft*.md`, `we'ird.txt`"
    )
