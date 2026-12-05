"""The OAuth app match rule (``app/services/credentials/oauth_app_match.py``).

Plan: docs/plans/plugin_credential_slots_plan.md §1 (T1). Pure functions; apps
are plain namespaces with ``name``, ``enabled`` and ``match_uris``.

The API-observable path (``GET /oauth-apps/match``) is covered in
``tests/api/credentials/test_oauth_apps_match.py``.
"""

from types import SimpleNamespace

import pytest

from app.services.credentials.oauth_app_match import (
    default_match_uris,
    match_length,
    normalize_service_uri,
    rank_apps,
    validate_match_uris,
)


def _app(name: str, *uris: str, enabled: bool = True) -> SimpleNamespace:
    return SimpleNamespace(name=name, enabled=enabled, match_uris=list(uris))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # Scheme ignored; bare host accepted.
        ("https://odoo.example.com", "odoo.example.com"),
        ("http://odoo.example.com", "odoo.example.com"),
        ("odoo.example.com", "odoo.example.com"),
        # Host is lowercased, the path keeps its case.
        ("https://Odoo.EXAMPLE.com/Api", "odoo.example.com/Api"),
        # Default ports dropped, others kept.
        ("https://odoo.example.com:443/api", "odoo.example.com/api"),
        ("http://odoo.example.com:80", "odoo.example.com"),
        ("https://odoo.example.com:8443/api", "odoo.example.com:8443/api"),
        ("host.docker.internal:9055", "host.docker.internal:9055"),
        # Trailing slash stripped; userinfo, query and fragment dropped.
        ("https://odoo.example.com/api/", "odoo.example.com/api"),
        ("https://odoo.example.com/", "odoo.example.com"),
        ("https://user:pw@odoo.example.com/api?x=1#frag", "odoo.example.com/api"),
        # Surrounding whitespace trimmed.
        ("  https://odoo.example.com  ", "odoo.example.com"),
    ],
)
def test_normalize_service_uri(value: str, expected: str) -> None:
    assert normalize_service_uri(value) == expected


@pytest.mark.parametrize("value", ["", "   ", "https://", "https:///path", "http://:80"])
def test_unnormalisable_values_are_none(value: str) -> None:
    assert normalize_service_uri(value) is None


def test_match_length_equal_and_slash_boundary_prefix() -> None:
    # Equal → the URI's length.
    assert match_length("a.com/x", "a.com/x") == len("a.com/x")
    # Prefix on a "/" boundary.
    assert match_length("a.com/x/y", "a.com/x") == len("a.com/x")
    assert match_length("a.com/x", "a.com") == len("a.com")
    # Not on a boundary: no match.
    assert match_length("a.com/xy", "a.com/x") is None
    assert match_length("odoo.example.com", "odoo.example") is None
    # A longer URI never covers a shorter slot.
    assert match_length("a.com", "a.com/x") is None


def test_rank_apps_longest_first_then_name_and_disabled_excluded() -> None:
    host = _app("Host", "https://api.example.com")
    deep = _app("Deep", "https://api.example.com/v2")
    deep_twin = _app("Alpha", "api.example.com/v2/")
    disabled = _app("Disabled", "https://api.example.com/v2/odoo", enabled=False)
    sibling = _app("Sibling", "https://api.example.com/v")
    other = _app("Other", "https://other.example.com")
    apps = [host, deep, deep_twin, disabled, sibling, other]

    ranked = rank_apps(apps, "https://API.example.com:443/v2/odoo/")
    # Longest matching URI first; ties broken by name; the disabled app
    # (which would match longest) and non-boundary/foreign apps excluded.
    assert [a.name for a in ranked] == ["Alpha", "Deep", "Host"]

    # The best of an app's URIs counts.
    multi = _app("Multi", "https://other.example.com", "https://api.example.com/v2/odoo")
    assert [a.name for a in rank_apps([deep, multi], "api.example.com/v2/odoo")] == [
        "Multi",
        "Deep",
    ]

    # The scheme on either side is irrelevant; a bare-host app matches.
    assert rank_apps([_app("Bare", "api.example.com")], "http://api.example.com/x") != []

    # An unnormalisable service URI matches nothing.
    assert rank_apps(apps, "https://") == []
    # Apps with no match_uris never match.
    assert rank_apps([_app("Empty")], "https://api.example.com") == []


def test_default_match_uris_dedupes_on_the_normalised_form() -> None:
    assert default_match_uris("https://odoo.example.com", "https://odoo.example.com/") == [
        "https://odoo.example.com"
    ]
    assert default_match_uris(
        "https://sso.example.com", "https://api.example.com/v1"
    ) == ["https://sso.example.com", "https://api.example.com/v1"]
    assert default_match_uris(None, "https://api.example.com") == ["https://api.example.com"]
    assert default_match_uris("", None) == []
    assert default_match_uris(None, None) == []


def test_validate_match_uris_limits_and_dedupe() -> None:
    assert validate_match_uris(None) is None
    assert validate_match_uris([" https://a.com ", "a.com/", "b.com"]) == [
        "https://a.com",
        "b.com",
    ]
    with pytest.raises(ValueError):
        validate_match_uris([f"h{i}.example.com" for i in range(21)])
    assert len(validate_match_uris([f"h{i}.example.com" for i in range(20)]) or []) == 20
    with pytest.raises(ValueError):
        validate_match_uris(["a.com/" + "x" * 2048])
    with pytest.raises(ValueError):
        validate_match_uris(["https://"])
