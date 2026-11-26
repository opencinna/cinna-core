"""The reserved custom Details file: which one wins, and how HTML is served.

Pure functions only (contract C1 and C4). Every data path (revision
snapshot, desktop git commit, live env cache) probes the two paths into
:class:`FileProbe` values and hands them to :func:`resolve_custom`, so the
precedence and fallback rules live in one place.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from html import unescape
from typing import Literal

from app.services.agents.agent_details.html_tokens import Token, tokens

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
_WHITESPACE = "\t\n\f\r "
#: Characters that turn a preceding ``<`` into markup.
_TAG_START_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ!/?")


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


def _attr(tag: Token, name: str) -> str | None:
    """The first ``name`` attribute of ``tag``, entity-decoded, as browsers
    read it; ``None`` when absent."""
    for attr_name, value in tag.attrs:
        if attr_name == name:
            return unescape(value) if "&" in value else value
    return None


def _is_meta(tag: Token, attr: str, value: str, *, skip_template: bool = True) -> bool:
    """A ``<meta>`` whose first ``attr`` equals ``value``, compared
    case-insensitively; inert template content counts only when
    ``skip_template`` is false."""
    if tag.kind != "start" or tag.name != "meta":
        return False
    if skip_template and tag.in_template:
        return False
    found = _attr(tag, attr)
    return found is not None and found.lower() == value


def _remove_refresh_meta(text: str, token_list: list[Token]) -> str:
    """Drop every real ``<meta http-equiv="refresh">`` tag (C4).

    Text between the cuts is copied as is. When a cut would join a text
    ``<`` to a following ``a``-``z``, ``!``, ``/`` or ``?`` (and so create a
    tag that was not there), a single space is left in its place.
    """
    pieces: list[str] = []
    pos = 0
    for token in token_list:
        # Template content is inert, but the scanner's template tracking can
        # disagree with a browser's, so removal ignores it.
        if not _is_meta(token, "http-equiv", "refresh", skip_template=False):
            continue
        pieces.append(text[pos : token.start])
        pos = token.end
    if not pieces:
        return text
    pieces.append(text[pos:])
    out: list[str] = [pieces[0]]
    for piece in pieces[1:]:
        if out[-1].endswith("<") and piece[:1] in _TAG_START_CHARS:
            out.append(" ")
        out.append(piece)
    return "".join(out)


def _head_insert_point(text: str, token_list: list[Token]) -> tuple[int, bool]:
    """Where the C4 tags go: ``(offset, head_exists)``.

    ``<html>`` and ``<head>`` count only when preceded by nothing but a BOM,
    whitespace, doctypes and comments (and ``<html>`` before ``<head>``).
    """
    pos = 1 if text.startswith("\ufeff") else 0
    insert_at = pos
    seen_html = False
    for token in token_list:
        gap = text[pos : token.start]
        ws_end = pos + len(gap) - len(gap.lstrip(_WHITESPACE))
        if not seen_html:
            insert_at = ws_end
        if ws_end < token.start:
            break
        if token.kind == "comment":
            pos = token.end
            continue
        if token.kind == "start" and token.name == "html" and not seen_html:
            seen_html = True
            pos = insert_at = token.end
            continue
        if token.kind == "start" and token.name == "head":
            return token.end, True
        break
    else:
        if not seen_html:
            gap = text[pos:]
            insert_at = pos + len(gap) - len(gap.lstrip(_WHITESPACE))
    return insert_at, False


def normalise_html(text: str) -> str:
    """Remove every ``<meta http-equiv="refresh">`` tag, insert the C4 CSP tag
    as the first child of ``<head>`` (creating the head when there is none)
    and a viewport tag after it when the page has none. Nothing else in the
    page changes.

    Tags are found with :mod:`.html_tokens`, a linear scanner that follows
    the browser tokenizer, so a ``<head>`` or ``<meta>`` inside a comment or a
    raw-text element (``<title>``, ``<style>``, ...) is text.
    """
    token_list = list(tokens(text))
    cut = _remove_refresh_meta(text, token_list)
    if cut is not text:
        text, token_list = cut, list(tokens(cut))
    has_viewport = any(_is_meta(t, "name", "viewport") for t in token_list)
    tags = CSP_META_TAG if has_viewport else CSP_META_TAG + VIEWPORT_META_TAG
    insert_at, head_exists = _head_insert_point(text, token_list)
    if head_exists:
        return text[:insert_at] + tags + text[insert_at:]
    return text[:insert_at] + "<head>" + tags + "</head>" + text[insert_at:]


def serve_content(resolution: CustomResolution) -> str | None:
    """The custom content as served: HTML normalised, markdown unchanged."""
    if resolution.text is None:
        return None
    if resolution.format == "html":
        return normalise_html(resolution.text)
    return resolution.text
