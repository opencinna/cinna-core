"""The generated Details summary: a fixed-order markdown template (C4).

No LLM call. :class:`DetailsFacts` holds plain strings and lists, one field
per C4 section, and has no field for workflow, refiner, router, schedule,
webhook or handover prompts, credential values or template data, so those
cannot leak by construction. Author text is escaped so the summary emits no
links, images or raw HTML of its own.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

EMPTY_SUMMARY = "_No details are available for this agent yet._"

#: Untouched template text of ENTRYPOINT_PROMPT.md; treated as "no entrypoint".
ENTRYPOINT_PLACEHOLDER = (
    "[Replace this placeholder with a simple 1-2 sentence message that triggers "
    "your workflow execution. Do NOT include any headers, markdown formatting, or "
    "explanations - just the plain message text.]"
)

_PROVIDED_BY_PHRASES = {
    "user": "you provide",
    "publisher": "provided by the publisher",
    "template": "you provide (from the publisher's template)",
}
#: Characters that would open a link, image, autolink or raw HTML.
_ESCAPE_RE = re.compile(r"([\\\[\]<>])")
#: A line that would turn into a heading, a setext underline or a rule.
_BLOCK_MARKER_RE = re.compile(r"^(\s*)(#|=+\s*$|-{3,}\s*$|\*{3,}\s*$|_{3,}\s*$)")


@dataclass
class Offers:
    webapp: bool = False
    dashboards: list[str] = field(default_factory=list)
    agent_api: bool = False
    webhooks: list[str] = field(default_factory=list)
    handovers: list[str] = field(default_factory=list)


@dataclass
class DetailsFacts:
    """Everything the summary may show. Tuples are ``(name, description)``
    unless noted; ``credentials`` are ``(name, type, description,
    provided_by)``; ``schedules`` are ``(name, cadence, paused)``."""

    about: str | None = None
    entrypoint: str | None = None
    example_prompts: list[str] = field(default_factory=list)
    commands: list[tuple[str, str | None]] = field(default_factory=list)
    schedules: list[tuple[str, str, bool]] = field(default_factory=list)
    skills: list[tuple[str, str | None]] = field(default_factory=list)
    plugins: list[tuple[str, str | None]] = field(default_factory=list)
    credentials: list[tuple[str, str | None, str | None, str | None]] = field(
        default_factory=list
    )
    mcp_servers: list[str] = field(default_factory=list)
    offers: Offers = field(default_factory=Offers)
    release_notes: str | None = None


def _escape(text: str) -> str:
    return _ESCAPE_RE.sub(r"\\\1", text)


def _one_line(text: str | None) -> str:
    """The first non-empty line, trimmed and escaped."""
    if not text:
        return ""
    for line in str(text).splitlines():
        if line.strip():
            return _escape(line.strip())
    return ""


def _block(text: str | None) -> str:
    """Multi-line author text, escaped line by line, blank runs collapsed."""
    if not text or not str(text).strip():
        return ""
    lines: list[str] = []
    for raw in str(text).strip().splitlines():
        line = _escape(raw.rstrip())
        line = _BLOCK_MARKER_RE.sub(lambda m: m.group(1) + "\\" + m.group(2), line)
        if not line.strip() and lines and not lines[-1].strip():
            continue
        lines.append(line)
    return "\n".join(lines)


def _item(
    name: str,
    description: str | None = None,
    note: str | None = None,
    *,
    escape: bool = True,
) -> str:
    """``- **name** (note): description``; ``escape=False`` when the
    description is already escaped."""
    label = f"**{_one_line(name)}**"
    if note:
        label += f" ({note})"
    detail = _one_line(description) if escape else (description or "")
    return f"- {label}: {detail}" if detail else f"- {label}"


def _about(facts: DetailsFacts) -> str:
    return _block(facts.about)


def _how_to_start(facts: DetailsFacts) -> str:
    if (facts.entrypoint or "").strip() == ENTRYPOINT_PLACEHOLDER:
        return ""
    body = _block(facts.entrypoint)
    if not body:
        return ""
    return "\n".join(f"> {line}" if line.strip() else ">" for line in body.splitlines())


def _things_to_ask(facts: DetailsFacts) -> str:
    return "\n".join(
        f"- {line}" for line in (_one_line(p) for p in facts.example_prompts) if line
    )


def _commands(facts: DetailsFacts) -> str:
    lines = []
    for name, description in facts.commands:
        detail = _one_line(description)
        label = f"`/run:{name}`"
        lines.append(f"- {label}: {detail}" if detail else f"- {label}")
    return "\n".join(lines)


def _schedules(facts: DetailsFacts) -> str:
    return "\n".join(
        _item(name, cadence, "paused" if paused else None)
        for name, cadence, paused in facts.schedules
        if _one_line(name)
    )


def _skills_and_plugins(facts: DetailsFacts) -> str:
    lines = [_item(n, d) for n, d in facts.skills if _one_line(n)]
    lines += [_item(n, d, "plugin") for n, d in facts.plugins if _one_line(n)]
    return "\n".join(lines)


def _connects_to(facts: DetailsFacts) -> str:
    lines = []
    for name, cred_type, description, provided_by in facts.credentials:
        if not _one_line(name):
            continue
        phrase = _PROVIDED_BY_PHRASES.get(provided_by or "")
        detail = ". ".join(p for p in (phrase, _one_line(description)) if p)
        lines.append(_item(name, detail, _one_line(cred_type) or None, escape=False))
    lines += [
        f"- MCP server **{_one_line(n)}**" for n in facts.mcp_servers if _one_line(n)
    ]
    return "\n".join(lines)


def _names(values: list[str]) -> str:
    return ", ".join(v for v in (_one_line(x) for x in values) if v)


def _also_offers(facts: DetailsFacts) -> str:
    offers = facts.offers
    lines = []
    if offers.webapp:
        lines.append("- A web app")
    if _names(offers.dashboards):
        lines.append(f"- Dashboards: {_names(offers.dashboards)}")
    if offers.agent_api:
        lines.append("- An agent API")
    if _names(offers.webhooks):
        lines.append(f"- Webhooks: {_names(offers.webhooks)}")
    if _names(offers.handovers):
        lines.append(f"- Hands over to: {_names(offers.handovers)}")
    return "\n".join(lines)


def _whats_new(facts: DetailsFacts) -> str:
    return _block(facts.release_notes)


_SECTIONS = (
    ("About", _about),
    ("How to start", _how_to_start),
    ("Things you can ask", _things_to_ask),
    ("Commands", _commands),
    ("Runs on its own", _schedules),
    ("Skills and plugins", _skills_and_plugins),
    ("Connects to", _connects_to),
    ("Also offers", _also_offers),
    ("What's new", _whats_new),
)


def render_markdown(facts: DetailsFacts) -> str:
    """The summary in the fixed C4 heading order; empty sections are left out."""
    parts = []
    for heading, render in _SECTIONS:
        body = render(facts)
        if body:
            parts.append(f"## {heading}\n\n{body}")
    return "\n\n".join(parts) + "\n" if parts else EMPTY_SUMMARY + "\n"
