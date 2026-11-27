"""Unit tests for the custom Details file rules (contract C1 / C4).

Pure functions in ``app.services.agents.agent_details.custom_file``:
``resolve_custom`` (precedence, 1 MiB cap, UTF-8, whitespace-only = absent,
warning order) and ``normalise_html`` / ``serve_content`` (CSP first child of
``<head>``, head created, viewport only when absent, every meta refresh
removed outside comments and raw text, nothing else changes).

The API-observable paths (publish snapshot, desktop commit, live cache) are
covered in ``tests/api/catalog/catalog_item_details_test.py``,
``tests/api/catalog/catalog_desktop_details_test.py`` and
``tests/api/agents/core/agents_details_test.py``.
"""

from app.services.agents.agent_details.custom_file import (
    ABSENT,
    CSP_META_TAG,
    DETAILS_HTML_PATH,
    DETAILS_MD_PATH,
    MAX_DETAILS_BYTES,
    VIEWPORT_META_TAG,
    CustomResolution,
    FileProbe,
    normalise_html,
    resolve_custom,
    serve_content,
)


def _file(data: bytes) -> FileProbe:
    return FileProbe(exists=True, size=len(data), data=data)


HTML = _file(b"<html><head></head><body>Hi</body></html>")
MD = _file(b"# Hello\n")


# ── Constants pinned to the contract ─────────────────────────────────────


def test_constants_match_the_contract() -> None:
    assert DETAILS_HTML_PATH == "docs/AGENT_DETAILS.html"
    assert DETAILS_MD_PATH == "docs/AGENT_DETAILS.md"
    assert MAX_DETAILS_BYTES == 1_048_576
    assert CSP_META_TAG == (
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
        "style-src 'unsafe-inline'; img-src data:; font-src data:; base-uri 'none'; "
        "form-action 'none'\">"
    )
    assert VIEWPORT_META_TAG == (
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
    )


# ── resolve_custom: single file / none ───────────────────────────────────


def test_html_only_wins_as_html() -> None:
    r = resolve_custom(HTML, ABSENT)
    assert (r.format, r.warnings, r.rejected) == ("html", [], {})
    assert r.text == "<html><head></head><body>Hi</body></html>"
    assert r.winner_path == DETAILS_HTML_PATH


def test_md_only_wins_as_markdown() -> None:
    r = resolve_custom(ABSENT, MD)
    assert (r.format, r.text, r.warnings) == ("markdown", "# Hello\n", [])
    assert r.winner_path == DETAILS_MD_PATH


def test_neither_file_means_no_custom_and_no_warning() -> None:
    r = resolve_custom(ABSENT, ABSENT)
    assert r == CustomResolution()
    assert r.winner_path is None


def test_exactly_the_cap_passes_and_one_more_byte_is_too_large() -> None:
    at_cap = b"a" * MAX_DETAILS_BYTES
    r = resolve_custom(ABSENT, _file(at_cap))
    assert r.format == "markdown" and r.warnings == []
    assert len(r.text) == MAX_DETAILS_BYTES

    over = b"a" * (MAX_DETAILS_BYTES + 1)
    r = resolve_custom(ABSENT, _file(over))
    assert r.format is None and r.text is None
    assert r.warnings == ["too_large"]
    assert r.rejected == {DETAILS_MD_PATH: "too_large"}

    # Size known to be over the cap without a read (stat / meta only).
    r = resolve_custom(FileProbe(exists=True, size=MAX_DETAILS_BYTES + 1), ABSENT)
    assert r.warnings == ["too_large"]
    assert r.rejected == {DETAILS_HTML_PATH: "too_large"}


# ── resolve_custom: precedence and fallback ──────────────────────────────


def test_both_present_html_wins_with_both_present() -> None:
    r = resolve_custom(HTML, MD)
    assert r.format == "html"
    assert r.warnings == ["both_present"]
    assert r.rejected == {}


def test_html_too_large_falls_back_to_md_with_both_codes_in_order() -> None:
    big = FileProbe(exists=True, size=MAX_DETAILS_BYTES + 10)
    r = resolve_custom(big, MD)
    assert r.format == "markdown" and r.text == "# Hello\n"
    assert r.warnings == ["both_present", "too_large"]
    assert r.rejected == {DETAILS_HTML_PATH: "too_large"}


def test_both_unusable_means_generated_with_both_codes() -> None:
    big = FileProbe(exists=True, size=MAX_DETAILS_BYTES + 1)
    bad = _file(b"\xff\xfe\x00not utf8")
    r = resolve_custom(big, bad)
    assert r.format is None and r.text is None
    assert r.warnings == ["both_present", "too_large", "invalid_encoding"]
    assert r.rejected == {
        DETAILS_HTML_PATH: "too_large",
        DETAILS_MD_PATH: "invalid_encoding",
    }


def test_two_files_with_the_same_problem_report_the_code_once() -> None:
    big = FileProbe(exists=True, size=MAX_DETAILS_BYTES + 1)
    r = resolve_custom(big, big)
    assert r.warnings == ["both_present", "too_large"]


def test_invalid_utf8_is_invalid_encoding_and_falls_back() -> None:
    bad = _file(b"<html>\xc3\x28</html>")
    r = resolve_custom(bad, ABSENT)
    assert r.format is None
    assert r.warnings == ["invalid_encoding"]

    r = resolve_custom(bad, MD)
    assert r.format == "markdown"
    assert r.warnings == ["both_present", "invalid_encoding"]


def test_whitespace_only_counts_as_absent() -> None:
    blank = _file(b"  \n\t\r\n ")
    r = resolve_custom(blank, ABSENT)
    assert r == CustomResolution()

    # A blank HTML beside a real markdown file: md wins, no both_present.
    r = resolve_custom(blank, MD)
    assert (r.format, r.warnings, r.rejected) == ("markdown", [], {})

    # Empty file too.
    r = resolve_custom(_file(b""), _file(b""))
    assert r == CustomResolution()


# ── normalise_html ───────────────────────────────────────────────────────


def test_csp_is_first_child_of_existing_head_and_viewport_added() -> None:
    page = '<!doctype html><HTML lang="en"><Head data-x="1"><title>T</title></Head><body>b</body></HTML>'
    out = normalise_html(page)
    head_open = '<Head data-x="1">'
    i = out.index(head_open) + len(head_open)
    assert out[i:].startswith(CSP_META_TAG + VIEWPORT_META_TAG + "<title>")
    # Removing the inserted tags gives back the input byte for byte.
    assert out.replace(CSP_META_TAG + VIEWPORT_META_TAG, "", 1) == page


def test_existing_viewport_is_kept_and_not_duplicated() -> None:
    page = (
        "<html><head><meta charset='utf-8'>"
        "<META NAME='viewport' content='width=500'></head><body></body></html>"
    )
    out = normalise_html(page)
    assert out.count("viewport") == 1
    assert out.startswith("<html><head>" + CSP_META_TAG + "<meta charset='utf-8'>")
    assert out.replace(CSP_META_TAG, "", 1) == page


def test_head_created_right_after_html_when_missing() -> None:
    page = '<html class="x"><body><p>hi</p></body></html>'
    out = normalise_html(page)
    assert out == (
        '<html class="x"><head>' + CSP_META_TAG + VIEWPORT_META_TAG + "</head>"
        "<body><p>hi</p></body></html>"
    )


def test_head_created_at_the_start_without_html_or_head() -> None:
    page = "<p>Just a fragment</p>"
    out = normalise_html(page)
    assert out == "<head>" + CSP_META_TAG + VIEWPORT_META_TAG + "</head>" + page


def test_header_tag_is_not_mistaken_for_head() -> None:
    page = "<html><body><header>top</header></body></html>"
    out = normalise_html(page)
    assert out.startswith("<html><head>" + CSP_META_TAG)
    assert "<header>top</header>" in out


def test_serve_content_normalises_html_and_leaves_markdown_unchanged() -> None:
    md_text = "# Title\n\n<b>raw</b> stays as written\n"
    assert serve_content(resolve_custom(ABSENT, _file(md_text.encode()))) == md_text
    html = resolve_custom(_file(b"<html><head></head></html>"), ABSENT)
    assert serve_content(html) == (
        "<html><head>" + CSP_META_TAG + VIEWPORT_META_TAG + "</head></html>"
    )
    assert serve_content(CustomResolution()) is None


# ── Review fixes: only real document tags count ──────────────────────────


def test_head_inside_a_leading_comment_is_not_the_head() -> None:
    page = (
        "<!-- <head> --><html><head><title>x</title></head>"
        "<body><img src=https://t.example/p.gif></body></html>"
    )
    out = normalise_html(page)
    assert out == page.replace(
        "<html><head>", "<html><head>" + CSP_META_TAG + VIEWPORT_META_TAG, 1
    )
    assert out.startswith("<!-- <head> --><html><head>" + CSP_META_TAG)


def test_head_inside_a_title_is_not_the_head() -> None:
    page = "<html><title><head></title><body>b</body></html>"
    out = normalise_html(page)
    assert out.startswith(
        "<html><head>" + CSP_META_TAG + VIEWPORT_META_TAG + "</head><title>"
    )


def test_viewport_inside_a_comment_does_not_count() -> None:
    page = '<!-- <meta name=viewport content="x"> --><html><head></head><body></body></html>'
    out = normalise_html(page)
    assert out == page.replace(
        "<html><head>", "<html><head>" + CSP_META_TAG + VIEWPORT_META_TAG, 1
    )


def test_head_is_created_after_the_doctype_without_html_or_head() -> None:
    out = normalise_html("<!DOCTYPE html><body>hi</body>")
    assert out == (
        "<!DOCTYPE html><head>"
        + CSP_META_TAG
        + VIEWPORT_META_TAG
        + "</head><body>hi</body>"
    )


def test_head_is_created_after_a_bom_and_leading_comments() -> None:
    out = normalise_html("﻿<!-- a -->\n<p>x</p>")
    assert out == (
        "﻿<!-- a -->\n<head>" + CSP_META_TAG + VIEWPORT_META_TAG + "</head><p>x</p>"
    )


def test_nul_byte_is_invalid_encoding_and_falls_back() -> None:
    r = resolve_custom(_file(b"<html>a\x00b</html>"), MD)
    assert r.format == "markdown"
    assert r.warnings == ["both_present", "invalid_encoding"]
    assert r.rejected == {DETAILS_HTML_PATH: "invalid_encoding"}
    alone = resolve_custom(ABSENT, _file(b"# a\x00"))
    assert alone.format is None and alone.warnings == ["invalid_encoding"]


# ── normalise_html: meta refresh removal ─────────────────────────────────

_PREFIX = "<html><head>" + CSP_META_TAG + VIEWPORT_META_TAG


def _expected(head_rest: str) -> str:
    return _PREFIX + head_rest + "</head><body>x</body></html>"


def test_refresh_meta_is_removed_in_every_spelling() -> None:
    spellings = [
        '<meta http-equiv="refresh" content="0; url=https://e.com">',
        '<meta HTTP-EQUIV="Refresh" content="5">',
        "<meta http-equiv='refresh' content='0'>",
        "<meta http-equiv=REFRESH content=0>",
        '<meta content="0; url=https://e.com" http-equiv="refresh">',
        '<meta http-equiv="refresh" content="0" />',
        '<META Http-Equiv = "refresh" content="a > b">',
    ]
    for tag in spellings:
        page = "<html><head><title>t</title>" + tag + "</head><body>x</body></html>"
        assert normalise_html(page) == _expected("<title>t</title>"), tag


def test_multiple_refresh_tags_are_all_removed_and_others_kept() -> None:
    page = (
        '<html><head><meta http-equiv="refresh" content="1"><meta charset="utf-8">'
        "<meta http-equiv=refresh content=2></head><body>x</body></html>"
    )
    assert normalise_html(page) == _expected('<meta charset="utf-8">')


def test_refresh_is_removed_in_a_document_without_head() -> None:
    out = normalise_html('<p>a</p><meta http-equiv="refresh" content="0"><p>b</p>')
    assert out == (
        "<head>" + CSP_META_TAG + VIEWPORT_META_TAG + "</head><p>a</p><p>b</p>"
    )


def test_refresh_inside_a_comment_or_style_is_kept() -> None:
    page = (
        '<html><head><!-- <meta http-equiv="refresh" content="0"> -->'
        '<style>/* <meta http-equiv="refresh" content="0"> */</style>'
        "</head><body>x</body></html>"
    )
    assert normalise_html(page) == page.replace("<html><head>", _PREFIX, 1)


def test_other_http_equiv_and_lookalike_tags_are_byte_identical() -> None:
    page = (
        '<html><head><meta http-equiv="content-type" content="text/html">'
        '<meta name="refresh" content="0"><meta-refresh http-equiv="refresh">'
        '<meta content="http-equiv=refresh"></head><body>x</body></html>'
    )
    assert normalise_html(page) == page.replace("<html><head>", _PREFIX, 1)


# ── normalise_html: browser-equivalent tokenizing ────────────────────────

_REFRESH = "<meta http-equiv=refresh content=0>"


def _served_without_tags(page: str) -> str:
    """The page served after a leading ``<p></p>`` (so the head is created at
    the start), with the inserted C4 tags taken out again."""
    out = normalise_html("<p></p>" + page)
    return out.replace(CSP_META_TAG, "").replace(VIEWPORT_META_TAG, "")


def test_refresh_is_removed_where_a_browser_honours_it() -> None:
    cases = {
        '<meta http-equiv="refr&#101;sh" content=0>': "",
        '<meta http-equiv="&#x72;efresh" content=0>': "",
        "<noscript>" + _REFRESH + "</noscript>": "<noscript></noscript>",
        "<!-->" + _REFRESH: "<!-->",
        "<!--->" + _REFRESH: "<!--->",
        "<!-- a --!>" + _REFRESH: "<!-- a --!>",
        "<style></style foo>" + _REFRESH: "<style></style foo>",
        "<script></script/>" + _REFRESH: "<script></script/>",
        "<title-x></title-x>" + _REFRESH: "<title-x></title-x>",
        '<p class="<!--"></p>' + _REFRESH: '<p class="<!--"></p>',
        '<p title="<style>"></p>' + _REFRESH: '<p title="<style>"></p>',
        "<meta http-equiv=refresh content=0;url=a'b>": "",
        '<meta "x http-equiv=refresh content=0>': "",
        "<META HTTP-EQUIV=refresh content=0>": "",
        '<meta\thttp-equiv\n=\n"refresh" content=0>': "",
        '<meta/http-equiv="refresh"/content=0>': "",
        "<svg><style>" + _REFRESH + "</style></svg>": "<svg><style></style></svg>",
        "<template><svg></template>" + _REFRESH: "<template><svg></template>",
        "<template><math></template>" + _REFRESH: "<template><math></template>",
        "<svg></math><style>" + _REFRESH + "</style>": "<svg></math><style></style>",
        "<math></svg><title>" + _REFRESH + "</title>": "<math></svg><title></title>",
        "<template><style></template></style>" + _REFRESH: (
            "<template><style></template></style>"
        ),
        # Over-removal: a browser leaves svg at <p>, so the meta is <style>
        # text, but foreign content is sticky in the scanner.
        "<svg><p></svg><style>" + _REFRESH: "<svg><p></svg><style>",
        # Over-removal: inert template content is still cut.
        "<template>" + _REFRESH + "</template>": "<template></template>",
    }
    for page, rest in cases.items():
        assert _served_without_tags(page) == "<head></head><p></p>" + rest, page


def test_refresh_lookalikes_a_browser_ignores_are_kept() -> None:
    for page in [
        "<meta http-equiv=content-type http-equiv=refresh content=0>",
        "<meta/http-equiv=refresh/content=0>",
        "<!-- " + _REFRESH + " -->",
        "<style>" + _REFRESH + "</style>",
        "<textarea>" + _REFRESH + "</textarea>",
    ]:
        assert _served_without_tags(page) == "<head></head><p></p>" + page, page


def test_a_cut_never_creates_a_new_tag() -> None:
    out = _served_without_tags(
        "<<meta http-equiv=refresh>meta http-equiv=refresh content=0>"
    )
    assert out == "<head></head><p></p>< meta http-equiv=refresh content=0>"


def test_short_comment_closers_do_not_hide_the_head_or_a_viewport() -> None:
    assert normalise_html("<!--><html><head>x") == (
        "<!--><html><head>" + CSP_META_TAG + VIEWPORT_META_TAG + "x"
    )
    assert normalise_html("<!-- a --!><html><head>x") == (
        "<!-- a --!><html><head>" + CSP_META_TAG + VIEWPORT_META_TAG + "x"
    )
    viewport = "<!--><meta name=viewport content=x>"
    assert (
        normalise_html(viewport)
        == "<!--><head>" + CSP_META_TAG + "</head>" + viewport[5:]
    )


def test_normalise_html_is_linear_on_pathological_input() -> None:
    import time

    size = MAX_DETAILS_BYTES
    for unit in [
        "<meta ",
        "<meta '",
        '<meta "',
        "<!--",
        "<!-- -->",
        "<style",
        "<style>",
        "<head ",
        "<title>",
        "</style",
        "<svg>",
        "<template>",
        "<<",
        "<meta>",
        '<p class="<!--">',
        "<a b='",
        _REFRESH,
    ]:
        page = unit * (size // len(unit))
        started = time.process_time()
        normalise_html(page)
        elapsed = time.process_time() - started
        # Linear takes ~0.3 s on 1 MiB in isolation and up to ~1.5 s CPU under
        # xdist load (tighter bounds and timing ratios both flaked), while a
        # quadratic or backtracking regression on 1 MiB takes minutes, so 10 s
        # separates them.
        assert elapsed < 10.0, f"{unit!r}: {elapsed:.2f}s"
