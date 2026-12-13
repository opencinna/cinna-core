"""Agent Markdown → the Markdown Google Chat renders (``MARKUP_SYNTAX_MARKDOWN``).

The default outbound mode for Google Chat channels. Chat parses CommonMark
itself when a create or patch carries ``markupSyntax: MARKUP_SYNTAX_MARKDOWN``,
so headings, tables and numbered lists render natively and this module does
not *translate* — it only sanitises the few constructs Chat's Markdown does not
take, and otherwise sends the agent's text as written. The legacy translation
to Chat's own markup (``google_chat_format.markdown_to_chat``) is the
per-channel ``chat`` fallback and is untouched by anything here.

What changes, outside fenced blocks and inline code spans (masked first,
restored last, the same discipline as ``google_chat_format``):

* headings ``####``–``######`` → ``###``: Chat takes ``#``–``###`` only;
* images ``![alt](url)`` → ``[alt](url)``, or the bare URL for an empty alt:
  images are not documented for Markdown text;
* ``<br>`` → a newline (a space inside a table row, where a newline would end
  the row and break the table); ``<u>`` / ``</u>`` dropped, text kept;
* any other ``<`` that could open a tag gets a U+200B after it, so it is shown
  rather than parsed. **Exempt:** CommonMark autolinks (``<https://…>``,
  ``<mailto:…>``) and the mention forms an agent may write —
  ``<chat-user …>`` / ``</chat-user>`` and ``<users/{id}>``. Agents may mention
  people in both modes; nothing here neutralises a mention. Keep that
  exemption when editing the HTML step;
* list items nested by 2 or 3 spaces are re-indented to 4 spaces per level
  (Chat: "preceded by four spaces per nest level"), only when the text's
  smallest non-zero list indent is 2 or 3.

:func:`markdown_for_chat` is **total and idempotent**. Total because it sits on
the outbound path, where a formatting bug must degrade to "ugly message" and
never to "no message". Idempotent because ``replace_message`` falls back to
re-sending the raw text through ``send_message``, which runs it again.

Imports from ``google_chat_format`` only (its fence and table-row models, so
there is one grammar of "what is a fence line"); nothing imports back.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from app.services.server_channels.adapters.google_chat_format import (
    FENCE_RE,
    TABLE_ROW_RE,
)

# Mask sentinel for code spans. Stripped from the input first, so every
# occurrence after that is one this module put there (see the same reasoning
# on ``google_chat_format._MASK_OPEN``).
_MASK = "\x00"
_MASK_RE = re.compile(r"\x00(\d+)\x00")
_ZERO_WIDTH_SPACE = "​"

_INLINE_CODE_RE = re.compile(r"(`+)(.+?)\1")
_DEEP_HEADING_RE = re.compile(r"^( {0,3})#{4,6}(?=[ \t]|$)")
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
# Exact-tag pattern, so ``<users/…>`` is never mistaken for ``<u>``.
_UNDERLINE_RE = re.compile(r"</?u\s*>", re.IGNORECASE)
# Group 1 is a span that passes through untouched; a bare match of the second
# alternative is a ``<`` that could open a tag and gets neutralised.
_HTML_RE = re.compile(
    r"(<https?://[^\s<>|]+>"
    r"|<mailto:[^\s<>]+>"
    r"|<chat-user\b[^<>]*>"
    r"|</chat-user\s*>"
    r"|<users/[A-Za-z0-9_-]+>)"
    r"|<(?=[A-Za-z/!?])",
    re.IGNORECASE,
)
_LIST_ITEM_RE = re.compile(r"^( *)(?:[*+-]|\d+[.)])[ \t]+\S")


def markdown_for_chat(text: str | None) -> str:
    """Sanitise agent Markdown for Chat's Markdown renderer. Never raises."""
    if not text:
        return text or ""
    try:
        return _sanitise(text)
    except Exception:  # noqa: BLE001 — see the module docstring
        return text


def _sanitise(text: str) -> str:
    text = text.replace(_MASK, "").replace("\r\n", "\n").replace("\r", "\n")
    # ``<br>`` first, as its own pass: it can create lines, and everything
    # after this works line by line. Running it before the rest is what keeps
    # the function idempotent — a second run sees exactly the lines the
    # first run's later steps saw.
    lines = _map_prose_lines(text.split("\n"), _rewrite_breaks)
    lines = "\n".join(lines).split("\n")
    lines = _map_prose_lines(lines, _sanitise_line)
    return "\n".join(_reindent_lists(lines))


def _prose_mask(lines: list[str]) -> list[bool]:
    """``True`` for every line outside a fenced block (fence lines excluded).

    The raw-markdown fence model of ``google_chat_format._take_fenced_block``:
    a block closes only on a fence repeating the marker character it opened
    with, and an unclosed block runs to the end of the text.
    """
    prose: list[bool] = []
    open_marker: str | None = None
    for line in lines:
        fence = FENCE_RE.match(line)
        if fence is not None:
            marker = fence.group(2)[0]
            if open_marker is None:
                open_marker = marker
            elif marker == open_marker:
                open_marker = None
            prose.append(False)
            continue
        prose.append(open_marker is None)
    return prose


def _map_prose_lines(lines: list[str], transform: Callable[[str], str]) -> list[str]:
    return [
        transform(line) if is_prose else line
        for line, is_prose in zip(lines, _prose_mask(lines), strict=True)
    ]


def _rewrite_breaks(line: str) -> str:
    masked: list[str] = []
    body = _mask_code(line, masked)
    replacement = " " if TABLE_ROW_RE.match(line) else "\n"
    return _unmask(_BR_RE.sub(replacement, body), masked)


def _sanitise_line(line: str) -> str:
    masked: list[str] = []
    body = _mask_code(line, masked)
    body = _DEEP_HEADING_RE.sub(r"\1###", body)
    body = _IMAGE_RE.sub(_image_as_link, body)
    body = _UNDERLINE_RE.sub("", body)
    body = _HTML_RE.sub(_neutralise_tag, body)
    return _unmask(body, masked)


def _image_as_link(match: re.Match[str]) -> str:
    alt = match.group(1).strip()
    url = match.group(2)
    return f"[{alt}]({url})" if alt else url


def _neutralise_tag(match: re.Match[str]) -> str:
    exempt = match.group(1)
    if exempt is not None:
        return exempt
    return "<" + _ZERO_WIDTH_SPACE


def _reindent_lists(lines: list[str]) -> list[str]:
    """Re-indent 2- or 3-space list nesting to 4 spaces per level."""
    prose = _prose_mask(lines)
    indents = [
        len(match.group(1))
        for line, is_prose in zip(lines, prose, strict=True)
        if is_prose and (match := _LIST_ITEM_RE.match(line))
    ]
    if not indents:
        return lines
    # Levels count from the shallowest list item, so the top level lands at
    # column 0 (4+ leading spaces would read as an indented code block).
    base = min(indents)
    steps = [indent - base for indent in indents if indent > base]
    if not steps:
        return lines
    unit = min(steps)
    if unit not in (2, 3):
        return lines
    out: list[str] = []
    for line, is_prose in zip(lines, prose, strict=True):
        match = _LIST_ITEM_RE.match(line) if is_prose else None
        if match is None:
            out.append(line)
            continue
        indent = len(match.group(1))
        out.append(" " * ((indent - base) // unit * 4) + line[indent:])
    return out


def _mask_code(line: str, masked: list[str]) -> str:
    def mask(match: re.Match[str]) -> str:
        masked.append(match.group(0))
        return f"{_MASK}{len(masked) - 1}{_MASK}"

    return _INLINE_CODE_RE.sub(mask, line)


def _unmask(value: str, masked: list[str]) -> str:
    def restore(match: re.Match[str]) -> str:
        position = int(match.group(1))
        return masked[position] if 0 <= position < len(masked) else match.group(0)

    return _MASK_RE.sub(restore, value)


__all__ = ["markdown_for_chat"]
