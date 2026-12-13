"""Outbound payloads of ``GoogleChatAdapter`` per ``markup_syntax`` (V1-V3).

The HTTP client is faked, so what is asserted is the exact request the adapter
would send: the ``markupSyntax`` body field, the ``updateMask``, and the asker
prefix. The API-observable path is
``tests/api/server_channels/server_channels_status_notice_test.py``.
"""
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.services.server_channels.adapters.base import (
    ChannelConfigError,
    ChannelReplyTarget,
)
from app.services.server_channels.adapters.google_chat import GoogleChatAdapter
from app.services.server_channels.adapters.google_chat_format import markdown_to_chat

_THREAD = "spaces/AAA/threads/BBB"
_NOTICE = "spaces/AAA/messages/notice-1"
_MD = "MARKUP_SYNTAX_MARKDOWN"
_CHAT = "MARKUP_SYNTAX_CHAT"
_MD_CHANNEL = SimpleNamespace(config={})
_CHAT_CHANNEL = SimpleNamespace(config={"markup_syntax": "chat"})
_SRC = "## Title\n\n**bold** and [l](https://x.y)\n\n| a | b |\n|---|---|\n| 1 | 2 |"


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
        self.calls.append(
            {"method": method, "url": url, "params": params, "json": json}
        )
        return _Resp()

    async def __aenter__(self) -> "_Client":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _target(asker: str | None = None) -> ChannelReplyTarget:
    return ChannelReplyTarget(
        conversation_key="spaces/AAA",
        thread_key=_THREAD,
        mode="thread_reply",
        asker_external_id=asker,
    )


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


async def _send(channel, text, target) -> list[dict]:
    adapter = GoogleChatAdapter()
    client = _Client()
    with _transport(adapter, client):
        await adapter.send_message(channel, target, text)
    return client.calls


# ---------------------------------------------------------------------------
# markup_syntax resolution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({}, "markdown"),
        (None, "markdown"),
        ({"markup_syntax": "markdown"}, "markdown"),
        ({"markup_syntax": "chat"}, "chat"),
        ({"markup_syntax": "CHAT"}, "markdown"),
        ({"markup_syntax": "html"}, "markdown"),
        ({"markup_syntax": None}, "markdown"),
    ],
)
def test_markup_syntax_is_chat_only_for_the_literal_chat(config, expected) -> None:
    assert GoogleChatAdapter.markup_syntax(SimpleNamespace(config=config)) == expected


# ---------------------------------------------------------------------------
# V1: create / patch carry markupSyntax, the mask stays "text"
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_send_message_markdown_create_body() -> None:
    calls = await _send(_MD_CHANNEL, "hello **x**", _target())
    assert len(calls) == 1
    call = calls[0]
    assert call["method"] == "POST"
    assert call["json"]["markupSyntax"] == _MD
    assert call["json"]["thread"] == {"name": _THREAD}
    assert call["json"]["text"] == "hello **x**"
    assert call["params"] == {"messageReplyOption": "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"}


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["update_message", "replace_message"])
async def test_patch_keeps_mask_text_and_puts_markup_syntax_in_the_body(method) -> None:
    adapter = GoogleChatAdapter()
    client = _Client()
    with _transport(adapter, client):
        await getattr(adapter, method)(_MD_CHANNEL, _target(), _NOTICE, "answer")
    patches = [c for c in client.calls if c["method"] == "PATCH"]
    assert len(patches) == 1
    assert patches[0]["params"] == {"updateMask": "text"}
    assert patches[0]["json"] == {"text": "answer", "markupSyntax": _MD}
    assert "markupSyntax" not in patches[0]["params"]["updateMask"]


@pytest.mark.anyio
async def test_update_message_chat_mode_patch_body() -> None:
    adapter = GoogleChatAdapter()
    client = _Client()
    with _transport(adapter, client):
        await adapter.update_message(_CHAT_CHANNEL, _target(), _NOTICE, "**x**")
    assert client.calls[0]["params"] == {"updateMask": "text"}
    assert client.calls[0]["json"] == {"text": "*x*", "markupSyntax": _CHAT}


# ---------------------------------------------------------------------------
# V2: chat fallback is byte-identical to markdown_to_chat
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_missing_markup_syntax_defaults_to_markdown() -> None:
    for channel in (SimpleNamespace(config={}), SimpleNamespace(config=None)):
        calls = await _send(channel, "hi", _target())
        assert calls[0]["json"]["markupSyntax"] == _MD


@pytest.mark.anyio
async def test_chat_fallback_text_is_asker_prefix_plus_markdown_to_chat() -> None:
    calls = await _send(_CHAT_CHANNEL, _SRC, _target("users/X"))
    body = calls[0]["json"]
    assert body["markupSyntax"] == _CHAT
    assert body["text"] == "<users/X> " + markdown_to_chat(_SRC)


@pytest.mark.anyio
async def test_chat_fallback_with_a_mention_in_the_source_is_not_rewritten() -> None:
    src = "ping <users/7> about **it**"
    calls = await _send(_CHAT_CHANNEL, src, _target("users/X"))
    assert calls[0]["json"]["text"] == "<users/X> " + markdown_to_chat(src)


@pytest.mark.anyio
async def test_markdown_mode_does_not_translate_to_chat_markup() -> None:
    calls = await _send(_MD_CHANNEL, "**bold** ## x", _target())
    assert calls[0]["json"]["text"] == "**bold** ## x"


# ---------------------------------------------------------------------------
# V3: asker prefix + agent-written mentions
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_markdown_asker_prefix_is_a_chat_user_tag() -> None:
    calls = await _send(_MD_CHANNEL, "answer", _target("users/X"))
    assert calls[0]["json"]["text"] == '<chat-user data-user="users/X"> answer'


@pytest.mark.anyio
async def test_chat_asker_prefix_is_the_users_form() -> None:
    calls = await _send(_CHAT_CHANNEL, "answer", _target("users/X"))
    assert calls[0]["json"]["text"] == "<users/X> answer"


@pytest.mark.anyio
async def test_markdown_agent_mention_passes_through_and_asker_prefix_is_added() -> None:
    src = 'cc <chat-user data-user="users/2"> and <chat-user data-email="a@b">'
    calls = await _send(_MD_CHANNEL, src, _target("users/X"))
    assert calls[0]["json"]["text"] == '<chat-user data-user="users/X"> ' + src


@pytest.mark.anyio
async def test_chat_agent_mention_passes_through_and_asker_prefix_is_added() -> None:
    calls = await _send(_CHAT_CHANNEL, "cc <users/2>", _target("users/X"))
    assert calls[0]["json"]["text"] == "<users/X> cc <users/2>"


def test_address_asker_does_not_prefix_text_already_opening_with_the_mention() -> None:
    text = '<chat-user data-user="users/X"> hi'
    assert GoogleChatAdapter._address_asker(text, _target("users/X"), "markdown") == text


def test_address_asker_ignores_an_unsafe_asker_id() -> None:
    target = _target('users/X"><b>')
    assert GoogleChatAdapter._address_asker("t", target, "markdown") == "t"
    assert GoogleChatAdapter._address_asker("t", _THREAD, "markdown") == "t"


def test_addressed_chunks_prefix_every_chunk_within_the_limit() -> None:
    adapter = GoogleChatAdapter()
    text = "\n".join(f"line {i} " + "x" * 80 for i in range(200))
    chunks = adapter._addressed_chunks(text, _target("users/X"), "markdown")
    assert len(chunks) > 1
    assert all(c.startswith('<chat-user data-user="users/X"> ') for c in chunks)
    assert all(len(c) <= 4096 for c in chunks)


# ---------------------------------------------------------------------------
# build_sync_response, validate_config
# ---------------------------------------------------------------------------


def test_sync_response_always_carries_chat_markup() -> None:
    adapter = GoogleChatAdapter()
    body = adapter.build_sync_response("**hi**", _target("users/X"))
    assert body["markupSyntax"] == _CHAT
    assert body["text"] == "<users/X> *hi*"


@pytest.mark.parametrize("value", ["markdown", "chat", None])
def test_validate_config_accepts_known_syntaxes(value) -> None:
    GoogleChatAdapter().validate_config(
        {"project_number": "123", "markup_syntax": value}
    )


def test_validate_config_accepts_a_missing_key() -> None:
    GoogleChatAdapter().validate_config({"project_number": "123"})


@pytest.mark.parametrize("value", ["html", 1, "", True])
def test_validate_config_rejects_unknown_syntaxes(value) -> None:
    with pytest.raises(ChannelConfigError):
        GoogleChatAdapter().validate_config(
            {"project_number": "123", "markup_syntax": value}
        )


def test_addressed_chunks_do_not_double_an_opening_asker_mention() -> None:
    adapter = GoogleChatAdapter()
    mention = '<chat-user data-user="users/X"> '
    chunks = adapter._addressed_chunks(mention + "hi", _target("users/X"), "markdown")
    assert chunks == [mention + "hi"]
    chat = adapter._addressed_chunks("<users/X> hi", _target("users/X"), "chat")
    assert chat == ["<users/X> hi"]


def test_addressed_chunks_later_chunks_still_get_the_mention_within_limit() -> None:
    adapter = GoogleChatAdapter()
    mention = '<chat-user data-user="users/X"> '
    text = mention + "\n".join(f"line {i} " + "x" * 80 for i in range(200))
    chunks = adapter._addressed_chunks(text, _target("users/X"), "markdown")
    assert len(chunks) > 1
    assert chunks[0].startswith(mention) and not chunks[0].startswith(mention * 2)
    assert all(c.startswith(mention) for c in chunks[1:])
    assert all(len(c) <= 4096 for c in chunks)
