"""The reserved custom Details file: which one wins, and how HTML is served.

Pure functions only (contract C1 and C4). Every data path (revision
snapshot, desktop git commit, live env cache) probes the two paths into
:class:`FileProbe` values and hands them to :func:`resolve_custom`, so the
precedence and fallback rules live in one place.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

DETAILS_HTML_PATH = "docs/AGENT_DETAILS.html"
DETAILS_MD_PATH = "docs/AGENT_DETAILS.md"
#: Precedence order: the HTML page wins over the markdown file.
DETAILS_PATHS: tuple[str, str] = (DETAILS_HTML_PATH, DETAILS_MD_PATH)
#: One self-contained file, at most 1 MiB (C1).
MAX_DETAILS_BYTES = 1_048_576

#: Inserted as the first child of ``<head>`` of every custom HTML page (C4).
CSP_META_TAG = (
    '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
    "style-src 'unsafe-inline'; img-src data:; font-src data:; base-uri 'none'; "
    "form-action 'none'\">"
)
#: Added after the CSP tag when the page has no viewport tag of its own (C4).
VIEWPORT_META_TAG = (
    '<meta name="viewport" content="width=device-width, initial-scale=1">'
)

DetailsFormat = Literal["html", "markdown"]
WarningCode = Literal["both_present", "too_large", "invalid_encoding"]

#: Fixed order of the de-duplicated warning list.
_WARNING_ORDER: tuple[WarningCode, ...] = (
    "both_present",
    "too_large",
    "invalid_encoding",
)
_FORMAT_BY_PATH: dict[str, DetailsFormat] = {
    DETAILS_HTML_PATH: "html",
    DETAILS_MD_PATH: "markdown",
}

_HEAD_OPEN_RE = re.compile(r"<head(?:\s[^>]*)?>", re.IGNORECASE)
_HTML_OPEN_RE = re.compile(r"<html(?:\s[^>]*)?>", re.IGNORECASE)
_VIEWPORT_RE = re.compile(r"<meta\b[^>]*\bname\s*=\s*[\"']?viewport\b", re.IGNORECASE)
#: What may precede ``<html>`` / ``<head>``: whitespace, a doctype, comments.
_PROLOGUE_RE = re.compile(
    r"\s+|<!doctype\b[^>]*>|<!--.*?-->", re.IGNORECASE | re.DOTALL
)
#: Comments and raw-text elements, where a ``<meta>`` is not a tag.
_NOT_MARKUP_RE = re.compile(
    r"<!--.*?(?:-->|\Z)|<(title|textarea|template|noscript|script|style)\b.*?(?:</\1\s*>|\Z)",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True)
class FileProbe:
    """What a data path saw at one reserved path.

    ``data`` is read bounded to ``MAX_DETAILS_BYTES + 1`` and is ``None`` when
    the file is missing or ``size`` already shows it is over the cap.
    """

    exists: bool
    size: int | None = None
    data: bytes | None = None


ABSENT = FileProbe(exists=False)


@dataclass(frozen=True)
class CustomResolution:
    """The winning custom file, if any.

    ``rejected`` maps a path to the warning code that ruled it out; only the
    publish notices read it.
    """

    format: DetailsFormat | None = None
    text: str | None = None
    warnings: list[WarningCode] = field(default_factory=list)
    rejected: dict[str, WarningCode] = field(default_factory=dict)

    @property
    def winner_path(self) -> str | None:
        if self.format is None:
            return None
        return DETAILS_HTML_PATH if self.format == "html" else DETAILS_MD_PATH


NO_CUSTOM = CustomResolution()


def _examine(probe: FileProbe) -> tuple[str | None, WarningCode | None]:
    """``(text, None)`` when usable, ``(None, code)`` when rejected and
    ``(None, None)`` when absent (missing or whitespace only)."""
    if not probe.exists:
        return None, None
    too_large = (probe.size is not None and probe.size > MAX_DETAILS_BYTES) or (
        probe.data is not None and len(probe.data) > MAX_DETAILS_BYTES
    )
    if too_large:
        return None, "too_large"
    if probe.data is None:
        return None, None
    try:
        text = probe.data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None, "invalid_encoding"
    if "\x00" in text:
        # Valid UTF-8, but Postgres TEXT cannot store NUL: every path rejects
        # it here so the live cache and the catalog paths agree.
        return None, "invalid_encoding"
    if not text.strip():
        return None, None
    return text, None


def resolve_custom(html: FileProbe, md: FileProbe) -> CustomResolution:
    """Apply C1: HTML first, then markdown; an oversized or non-UTF-8 file is
    skipped with its warning; both present adds ``both_present``. A file that
    is only whitespace counts as absent and adds no warning."""
    examined = {
        DETAILS_HTML_PATH: _examine(html),
        DETAILS_MD_PATH: _examine(md),
    }
    codes: set[WarningCode] = set()
    rejected: dict[str, WarningCode] = {}
    present = 0
    winner: tuple[str, str] | None = None
    for path in DETAILS_PATHS:
        text, code = examined[path]
        if text is None and code is None:
            continue
        present += 1
        if code is not None:
            codes.add(code)
            rejected[path] = code
            continue
        if winner is None and text is not None:
            winner = (path, text)
    if present == 2:
        codes.add("both_present")
    warnings = [code for code in _WARNING_ORDER if code in codes]
    if winner is None:
        return CustomResolution(warnings=warnings, rejected=rejected)
    path, text = winner
    return CustomResolution(
        format=_FORMAT_BY_PATH[path], text=text, warnings=warnings, rejected=rejected
    )


def _skip_prologue(text: str, pos: int) -> int:
    """The position after any whitespace, doctype and comments from ``pos``."""
    while True:
        match = _PROLOGUE_RE.match(text, pos)
        if match is None or match.end() == pos:
            return pos
        pos = match.end()


def normalise_html(text: str) -> str:
    """Insert the C4 CSP tag as the first child of ``<head>`` (creating the
    head when there is none) and a viewport tag after it when the page has
    none. Nothing else in the page changes.

    ``<html>`` and ``<head>`` count only as real document tags: preceded by
    nothing but a BOM, whitespace, a doctype and comments (and ``<html>``
    before ``<head>``). A ``<head>`` inside a comment or ``<title>`` is text.
    """
    visible = _NOT_MARKUP_RE.sub("", text)
    tags = (
        CSP_META_TAG
        if _VIEWPORT_RE.search(visible)
        else CSP_META_TAG + VIEWPORT_META_TAG
    )
    pos = _skip_prologue(text, 1 if text.startswith("\ufeff") else 0)
    insert_at = pos
    html = _HTML_OPEN_RE.match(text, pos)
    if html is not None:
        insert_at = html.end()
        pos = _skip_prologue(text, insert_at)
    head = _HEAD_OPEN_RE.match(text, pos)
    if head is not None:
        return text[: head.end()] + tags + text[head.end() :]
    return text[:insert_at] + "<head>" + tags + "</head>" + text[insert_at:]


def serve_content(resolution: CustomResolution) -> str | None:
    """The custom content as served: HTML normalised, markdown unchanged."""
    if resolution.text is None:
        return None
    if resolution.format == "html":
        return normalise_html(resolution.text)
    return resolution.text
