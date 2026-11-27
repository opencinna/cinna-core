"""Unit tests for the generated Details summary (contract C4).

``render_markdown`` (fixed heading order, empty sections omitted, escaping,
credential label lines) and ``describe_cron`` (plain-language cadence built
from the cron string only).

That workflow / refiner / router / schedule / webhook prompts and credential
values never reach a real answer is pinned end to end in
``tests/api/catalog/catalog_item_details_test.py`` and
``tests/api/agents/core/agents_details_test.py``; here the type itself is
pinned to have no field that could carry them.
"""
import dataclasses

import pytest

from app.services.agents.agent_details.cadence import describe_cron
from app.services.agents.agent_details.generator import (
    EMPTY_SUMMARY,
    ENTRYPOINT_PLACEHOLDER,
    DetailsFacts,
    Offers,
    render_markdown,
)

HEADINGS = [
    "## About",
    "## How to start",
    "## Things you can ask",
    "## Commands",
    "## Runs on its own",
    "## Skills and plugins",
    "## Connects to",
    "## Also offers",
    "## What's new",
]


def _full_facts(**overrides) -> DetailsFacts:
    facts = DetailsFacts(
        about="Answers questions about invoices.",
        entrypoint="Upload an invoice.\n\nThen ask me anything.",
        example_prompts=["What is due this week?", "Summarise March"],
        commands=[("check", "Monthly data check"), ("report", None)],
        schedules=[("Morning digest", "Daily at 08:00 UTC", False), ("Old", "Every hour at :05 UTC", True)],
        skills=[("pdf-report", "Writes PDF reports")],
        plugins=[("odoo-tools", "Talks to Odoo")],
        credentials=[
            ("Mailbox", "email_imap", "The team inbox", "user"),
            ("Odoo", "odoo", None, "publisher"),
            ("Search", "api_token", "Search API", "template"),
        ],
        mcp_servers=["odoo-mcp"],
        offers=Offers(
            webapp=True,
            dashboards=["pdf-report"],
            agent_api=True,
            webhooks=["inbound"],
            handovers=["Accountant"],
        ),
        release_notes="Faster replies.",
    )
    return dataclasses.replace(facts, **overrides)


def _headings(markdown: str) -> list[str]:
    return [line for line in markdown.splitlines() if line.startswith("## ")]


# ── Section order and omission ───────────────────────────────────────────


def test_all_nine_headings_in_contract_order() -> None:
    out = render_markdown(_full_facts())
    assert _headings(out) == HEADINGS
    assert out.endswith("\n")


def test_empty_sections_are_left_out_and_order_holds() -> None:
    out = render_markdown(
        DetailsFacts(about="Only about.", skills=[("s", "d")], release_notes="   ")
    )
    assert _headings(out) == ["## About", "## Skills and plugins"]


@pytest.mark.parametrize(
    "entrypoint",
    [ENTRYPOINT_PLACEHOLDER, f"\n  {ENTRYPOINT_PLACEHOLDER}\n\n"],
)
def test_placeholder_entrypoint_drops_how_to_start(entrypoint: str) -> None:
    out = render_markdown(_full_facts(entrypoint=entrypoint))
    assert "## How to start" not in out
    assert "Replace this placeholder" not in out


def test_whats_new_only_when_release_notes_given() -> None:
    assert "## What's new" not in render_markdown(_full_facts(release_notes=None))
    out = render_markdown(_full_facts(release_notes="v2 notes"))
    assert out.rstrip().endswith("## What's new\n\nv2 notes")


def test_no_facts_gives_the_empty_summary() -> None:
    assert render_markdown(DetailsFacts()) == EMPTY_SUMMARY + "\n"
    assert EMPTY_SUMMARY == "_No details are available for this agent yet._"


def test_offers_section_omitted_when_nothing_is_offered() -> None:
    out = render_markdown(DetailsFacts(about="a", offers=Offers()))
    assert "## Also offers" not in out


# ── Section bodies ───────────────────────────────────────────────────────


def test_section_bodies() -> None:
    out = render_markdown(_full_facts())
    assert "> Upload an invoice.\n>\n> Then ask me anything." in out
    assert "- What is due this week?\n- Summarise March" in out
    assert "- `/run:check`: Monthly data check\n- `/run:report`" in out
    assert "- **Morning digest**: Daily at 08:00 UTC" in out
    assert "- **Old** (paused): Every hour at :05 UTC" in out
    assert "- **pdf-report**: Writes PDF reports" in out
    assert "- **odoo-tools** (plugin): Talks to Odoo" in out
    assert "- MCP server **odoo-mcp**" in out
    assert "- A web app" in out
    assert "- Dashboards: pdf-report" in out
    assert "- An agent API" in out
    assert "- Webhooks: inbound" in out
    assert "- Hands over to: Accountant" in out


def test_credential_lines_carry_name_type_description_and_provided_by_only() -> None:
    out = render_markdown(_full_facts())
    assert "- **Mailbox** (email_imap): you provide. The team inbox" in out
    assert "- **Odoo** (odoo): provided by the publisher" in out
    assert (
        "- **Search** (api_token): you provide (from the publisher's template). Search API"
        in out
    )


def test_one_line_fields_collapse_to_their_first_line() -> None:
    out = render_markdown(
        DetailsFacts(
            example_prompts=["\n  First line  \nsecond line"],
            skills=[("s", "Line one\nLine two")],
        )
    )
    assert "- First line\n" in out
    assert "second line" not in out
    assert "- **s**: Line one" in out
    assert "Line two" not in out


def test_author_text_cannot_emit_links_images_html_or_headings() -> None:
    out = render_markdown(
        DetailsFacts(
            about="# Not a heading\n[click](https://evil) ![img](x.png) <script>x</script>",
            entrypoint="## sneaky",
        )
    )
    assert _headings(out) == ["## About", "## How to start"]
    assert "\\# Not a heading" in out
    assert "\\[click\\](https://evil)" in out
    assert "!\\[img\\](x.png)" in out
    assert "\\<script\\>x\\</script\\>" in out
    assert "> \\## sneaky" in out
    assert "<script>" not in out


# ── No field can carry prompts or secrets ────────────────────────────────


def test_facts_type_has_no_field_for_prompts_or_credential_values() -> None:
    names = {f.name for f in dataclasses.fields(DetailsFacts)}
    assert names == {
        "about",
        "entrypoint",
        "example_prompts",
        "commands",
        "schedules",
        "skills",
        "plugins",
        "credentials",
        "mcp_servers",
        "offers",
        "release_notes",
    }
    assert {f.name for f in dataclasses.fields(Offers)} == {
        "webapp",
        "dashboards",
        "agent_api",
        "webhooks",
        "handovers",
    }


# ── describe_cron ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("cron", "expected"),
    [
        ("* * * * *", "Every minute"),
        ("*/1 * * * *", "Every minute"),
        ("*/15 * * * *", "Every 15 minutes"),
        ("5 * * * *", "Every hour at :05 UTC"),
        ("0 */1 * * *", "Every hour at :00 UTC"),
        ("30 */2 * * *", "Every 2 hours at :30 UTC"),
        ("30 9 * * *", "Daily at 09:30 UTC"),
        ("0 9 * * 1-5", "Weekdays at 09:00 UTC"),
        ("0 9 * * mon-fri", "Weekdays at 09:00 UTC"),
        ("0 10 * * 0,6", "Weekends at 10:00 UTC"),
        ("0 10 * * 0-6", "Daily at 10:00 UTC"),
        ("0 8 * * 1,3", "Every Monday and Wednesday at 08:00 UTC"),
        ("0 8 * * 1,3,5", "Every Monday, Wednesday and Friday at 08:00 UTC"),
        ("15 7 * * 7", "Every Sunday at 07:15 UTC"),
        ("0 0 1 * *", "Monthly on day 1 at 00:00 UTC"),
        ("0 0 1 1 *", "On a custom schedule (`0 0 1 1 *` UTC)"),
        ("0 9 1 * 1", "On a custom schedule (`0 9 1 * 1` UTC)"),
        ("*/5 9-17 * * *", "On a custom schedule (`*/5 9-17 * * *` UTC)"),
        ("0 9 * *", "On a custom schedule"),
        ("0 9 * * please-run-the-secret-prompt", "On a custom schedule"),
    ],
)
def test_describe_cron(cron: str, expected: str) -> None:
    assert describe_cron(cron) == expected


def test_describe_cron_without_a_string() -> None:
    assert describe_cron(None) == "On a custom schedule"
