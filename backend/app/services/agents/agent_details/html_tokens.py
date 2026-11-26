"""A linear HTML start-tag scanner for the custom Details page (contract C4).

``normalise_html`` must find real ``<meta>``, ``<html>`` and ``<head>`` tags
the way a browser does, in time linear in the page size (it runs on every
Details read). This follows the WHATWG tokenizer for the parts that decide
what is markup: comments (``<!-->``, ``<!--->``, ``--!>``), bogus comments,
doctypes, attribute quoting, and the raw-text elements whose content is text.

Where the tree builder would change the answer, the scanner leans towards
treating content as markup, so a refresh tag is removed rather than missed:
``<noscript>`` is markup (clients render with scripting off), and from the
first ``<svg>`` / ``<math>`` start tag on no element switches to raw text
again (foreign content is sticky: tracking where a browser leaves it is the
tree builder's job, and a wrong guess would hide a tag). ``<template>``
content is markup but inert, so tags in it are flagged ``in_template``; the
flag over-approximates (any ``<template>`` opens, any ``</template>``
closes), and callers that remove tags should ignore it.

Every step either consumes the characters it scans or ends the scan, so the
whole pass is O(n).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import NamedTuple

_WS = "\t\n\f\r "
#: Elements whose content is text up to the matching end tag (HTML context).
_RAW_TEXT = frozenset(
    {"script", "style", "title", "textarea", "xmp", "iframe", "noembed", "noframes"}
)
_FOREIGN = frozenset({"svg", "math"})

_TAG_NAME_RE = re.compile(r"[^\t\n\f\r />]*")
_SKIP_BEFORE_ATTR_RE = re.compile(r"[\t\n\f\r /]*")
_SKIP_WS_RE = re.compile(r"[\t\n\f\r ]*")
_ATTR_NAME_RE = re.compile(r"=?[^\t\n\f\r />=]*")
_UNQUOTED_RE = re.compile(r"[^\t\n\f\r >]*")
_ALPHA = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ")


class Token(NamedTuple):
    """A markup token at ``text[start:end]``.

    ``kind`` is ``"start"``, ``"end"`` or ``"comment"`` (comments, bogus
    comments and doctypes). ``attrs`` holds raw (not entity-decoded) values in
    source order, duplicates included; only start tags carry them.
    """

    kind: str
    start: int
    end: int
    name: str = ""
    attrs: tuple[tuple[str, str], ...] = ()
    in_template: bool = False


def _comment_end(text: str, pos: int) -> int:
    """End of a comment whose body starts at ``pos`` (just after ``<!--``)."""
    if text.startswith(">", pos):
        return pos + 1
    if text.startswith("->", pos):
        return pos + 2
    while True:
        dash = text.find("--", pos)
        if dash == -1:
            return len(text)
        if text.startswith(">", dash + 2):
            return dash + 3
        if text.startswith("!>", dash + 2):
            return dash + 4
        pos = dash + 1


def _to_gt(text: str, pos: int) -> int:
    """End of a bogus comment or doctype: the next ``>``, or the text end."""
    gt = text.find(">", pos)
    return len(text) if gt == -1 else gt + 1


def _scan_tag(
    text: str, pos: int
) -> tuple[str, tuple[tuple[str, str], ...], bool, int] | None:
    """Tag name, attributes, self-closing flag and end offset of the tag
    whose name starts at ``pos``; ``None`` when the text ends inside it."""
    n = len(text)
    name_end = _TAG_NAME_RE.match(text, pos).end()  # type: ignore[union-attr]
    name = text[pos:name_end].lower()
    attrs: list[tuple[str, str]] = []
    k = name_end
    while True:
        skipped = _SKIP_BEFORE_ATTR_RE.match(text, k).end()  # type: ignore[union-attr]
        if skipped >= n:
            return None
        if text[skipped] == ">":
            # Self-closing only when the ``/`` is a separator, not the last
            # character of an unquoted value (``<svg x=a/>``).
            self_closing = skipped > k and text[skipped - 1] == "/"
            return name, tuple(attrs), self_closing, skipped + 1
        k = _ATTR_NAME_RE.match(text, skipped).end()  # type: ignore[union-attr]
        attr_name = text[skipped:k].lower()
        k = _SKIP_WS_RE.match(text, k).end()  # type: ignore[union-attr]
        if not text.startswith("=", k):
            attrs.append((attr_name, ""))
            continue
        k = _SKIP_WS_RE.match(text, k + 1).end()  # type: ignore[union-attr]
        if k >= n:
            return None
        quote = text[k]
        if quote in "\"'":
            close = text.find(quote, k + 1)
            if close == -1:
                return None
            attrs.append((attr_name, text[k + 1 : close]))
            k = close + 1
        elif quote == ">":
            attrs.append((attr_name, ""))
        else:
            value_end = _UNQUOTED_RE.match(text, k).end()  # type: ignore[union-attr]
            attrs.append((attr_name, text[k:value_end]))
            k = value_end


def _raw_text_end(text: str, pos: int, name: str) -> int:
    """Start of the end tag that closes raw-text element ``name``: ``</name``
    followed by whitespace, ``/`` or ``>`` (any case); the text end if none."""
    closer = re.compile(r"</" + re.escape(name) + r"[\t\n\f\r />]", re.IGNORECASE)
    match = closer.search(text, pos)
    return len(text) if match is None else match.start()


def tokens(text: str) -> Iterator[Token]:
    """Every comment-like token and every start and end tag, in order."""
    n = len(text)
    pos = 0
    foreign = False
    template = 0
    while True:
        lt = text.find("<", pos)
        if lt == -1 or lt + 1 >= n:
            return
        c = text[lt + 1]
        if c == "!":
            if text.startswith("--", lt + 2):
                end = _comment_end(text, lt + 4)
            else:
                end = _to_gt(text, lt + 2)
            yield Token("comment", lt, end)
            pos = end
        elif c == "?":
            end = _to_gt(text, lt + 1)
            yield Token("comment", lt, end)
            pos = end
        elif c == "/":
            if lt + 2 >= n:
                return
            c2 = text[lt + 2]
            if c2 == ">":
                pos = lt + 3
            elif c2 in _ALPHA:
                scanned = _scan_tag(text, lt + 2)
                if scanned is None:
                    return
                name, _, _, end = scanned
                if name == "template" and template:
                    template -= 1
                yield Token("end", lt, end, name)
                pos = end
            else:
                end = _to_gt(text, lt + 2)
                yield Token("comment", lt, end)
                pos = end
        elif c in _ALPHA:
            scanned = _scan_tag(text, lt + 1)
            if scanned is None:
                return
            name, attrs, _, end = scanned
            yield Token("start", lt, end, name, attrs, in_template=template > 0)
            pos = end
            if name == "template":
                template += 1
            elif foreign:
                pass
            elif name in _FOREIGN:
                foreign = True
            elif name == "plaintext":
                return
            elif name in _RAW_TEXT:
                pos = _raw_text_end(text, end, name)
        else:
            pos = lt + 1
