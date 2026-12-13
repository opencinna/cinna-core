"""``markdown_for_chat`` — the Markdown-mode sanitiser (V3).

Pure string logic. The wire payloads that carry its output are in
``test_google_chat_markup_payloads.py``; the API-observable path is
``tests/api/server_channels/server_channels_status_notice_test.py``.
"""
import pytest

from app.services.server_channels.adapters.google_chat_markdown import (
    markdown_for_chat,
)

_ZWSP = "​"


@pytest.mark.parametrize(
    ("src", "expected"),
    [
        ("#### h4", "### h4"),
        ("##### h5", "### h5"),
        ("###### h6", "### h6"),
        ("# h1", "# h1"),
        ("## h2", "## h2"),
        ("### h3", "### h3"),
    ],
)
def test_deep_headings_become_h3_and_shallow_ones_are_untouched(src, expected) -> None:
    assert markdown_for_chat(src) == expected


def test_images_become_links_or_bare_urls() -> None:
    assert markdown_for_chat("![a](https://x.y/i.png)") == "[a](https://x.y/i.png)"
    assert markdown_for_chat("![](https://x.y/i.png)") == "https://x.y/i.png"


def test_html_is_neutralised_but_autolinks_pass() -> None:
    out = markdown_for_chat("<div>x</div> <script>y</script>")
    assert "<div>" not in out and "<script>" not in out
    assert f"<{_ZWSP}div>" in out and f"<{_ZWSP}script>" in out
    assert markdown_for_chat("<https://x.y> <mailto:a@b>") == "<https://x.y> <mailto:a@b>"


def test_underline_is_stripped_and_br_becomes_newline() -> None:
    assert markdown_for_chat("<u>x</u> y") == "x y"
    assert markdown_for_chat("a<br>b<br/>c") == "a\nb\nc"


def test_br_inside_a_table_row_becomes_a_space() -> None:
    src = "| a | b |\n|---|---|\n| x<br>y | z |"
    assert markdown_for_chat(src) == "| a | b |\n|---|---|\n| x y | z |"


@pytest.mark.parametrize(
    "mention",
    [
        '<chat-user data-user="users/1">',
        '<chat-user data-email="a@b">',
        "<users/1>",
    ],
)
def test_agent_written_mentions_pass_through_unchanged(mention) -> None:
    src = f"hello {mention} please look"
    assert markdown_for_chat(src) == src


def test_closing_chat_user_tag_passes_through() -> None:
    src = '<chat-user data-user="users/1"></chat-user> hi'
    assert markdown_for_chat(src) == src


def test_users_mention_is_not_mistaken_for_underline() -> None:
    assert markdown_for_chat("<users/1> <u>x</u>") == "<users/1> x"


def test_div_next_to_a_mention_is_still_neutralised() -> None:
    out = markdown_for_chat('<div><chat-user data-user="users/1">')
    assert out == f'<{_ZWSP}div><chat-user data-user="users/1">'


def test_code_spans_and_fences_are_byte_identical() -> None:
    src = (
        "use `**kwargs` and `<T>` and `<div>` here\n"
        "```python\n"
        "def f(**kwargs): return List<T>\n"
        "<div>#### not a heading</div>\n"
        "![a](u)\n"
        "```\n"
        "~~~\n<script>\n~~~"
    )
    assert markdown_for_chat(src) == src


def test_two_space_nested_lists_become_four_space() -> None:
    src = "- a\n  - b\n    - c\n- d"
    assert markdown_for_chat(src) == "- a\n    - b\n        - c\n- d"


def test_four_space_nested_lists_are_unchanged() -> None:
    src = "- a\n    - b\n        - c"
    assert markdown_for_chat(src) == src


def test_empty_and_none_are_total() -> None:
    assert markdown_for_chat("") == ""
    assert markdown_for_chat(None) == ""


_MIXED = (
    "#### deep\n"
    "![a](https://x.y/i.png) and ![](https://x.y/j.png)\n"
    "<div>x</div> <u>u</u> <https://x.y> <users/1> "
    '<chat-user data-user="users/2">\n'
    "- a\n  - b\n    - c\n"
    "| h | i |\n|---|---|\n| x<br>y | z |\n"
    "line<br>break `<T>` ```\n"
    "```py\n<div>\n```\n"
)


def test_sanitiser_is_idempotent_over_a_mixed_sample() -> None:
    once = markdown_for_chat(_MIXED)
    assert markdown_for_chat(once) == once
    assert once != _MIXED


def test_two_space_list_keeps_the_top_level_at_column_zero() -> None:
    assert markdown_for_chat("  - a\n    - b") == "- a\n    - b"
    assert markdown_for_chat("- a\n  - b\n    - c") == "- a\n    - b\n        - c"
