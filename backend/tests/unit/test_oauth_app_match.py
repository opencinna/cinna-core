"""The OAuth app match rule (``app/services/credentials/oauth_app_match.py``).

Plan: docs/plans/plugin_credential_slots_plan.md §1 (T1). Pure functions; apps
are plain namespaces with ``name``, ``enabled`` and ``match_uris`` (plus
``default_service_uri`` for the exact tier).

The default Service URI helpers (``app/core/service_uri.py``) are covered at
the end: docs/plans/oauth_app_default_service_uri_plan.md §3 (D1–D4). Their
API-observable path is ``tests/api/credentials/test_oauth_apps_admin.py``; the
migration's inline copy is checked in
``tests/migrations/oauth_app_default_service_uri_test.py``.

The API-observable path (``GET /oauth-apps/match``) is covered in
``tests/api/credentials/test_oauth_apps_match.py``.
"""

from types import SimpleNamespace

import pytest

from app.core.service_uri import (
    derive_default_service_uri,
    usable_host,
    validate_default_service_uri,
    with_clash_suffix,
)
from app.services.credentials.oauth_app_match import (
    default_match_uris,
    match_length,
    normalize_service_uri,
    rank_apps,
    validate_match_uris,
)


def _app(
    name: str, *uris: str, enabled: bool = True, default: str | None = None
) -> SimpleNamespace:
    app = SimpleNamespace(name=name, enabled=enabled, match_uris=list(uris))
    if default is not None:
        app.default_service_uri = default
    return app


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


# ── Default Service URI (docs/plans/oauth_app_default_service_uri_plan.md D1–D4)

LOCAL_ODOO = (
    None,
    "http://host.docker.internal:9066",
    ["http://host.docker.internal:9066", "https://do.showheroes.com"],
    "Local Odoo (demo)",
)


@pytest.mark.parametrize(
    ("issuer", "api_base_url", "match_uris", "expected"),
    [
        # issuer wins over api_base_url and match_uris
        ("https://sso.example.com", "https://api.example.org", ["https://m.example.net"],
         "com.example.sso"),
        # api_base_url next
        (None, "https://api.example.org/v1", ["https://m.example.net"], "org.example.api"),
        ("", "https://api.example.org", [], "org.example.api"),
        # then match_uris in order
        (None, None, ["https://first.example.net", "https://second.example.net"],
         "net.example.first"),
        # port and path dropped; uppercase host lowered; bare host accepted
        ("https://SSO.Example.COM:8443/realms/x", None, [], "com.example.sso"),
        (None, "erp.example.com:8069/api", [], "com.example.erp"),
    ],
)
def test_derive_takes_the_first_usable_host_reversed(
    issuer, api_base_url, match_uris, expected
) -> None:
    assert derive_default_service_uri(issuer, api_base_url, match_uris, "Name") == expected


@pytest.mark.parametrize(
    "unusable",
    [
        "http://10.0.0.5:8069",
        "https://[::1]:8443",
        "http://localhost:8069",
        "https://odoo.local",
        "http://host.docker.internal:9055",
        "http://a.localhost",
        "https://bad_label.example.com",
        "https://",
        "   ",
    ],
)
def test_derive_skips_unusable_hosts_for_the_next_candidate(unusable: str) -> None:
    assert usable_host(unusable) is None
    assert derive_default_service_uri(
        unusable, unusable, [unusable, "https://next.example.com"], "Name"
    ) == "com.example.next"


def test_derive_the_local_odoo_inputs() -> None:
    assert derive_default_service_uri(*LOCAL_ODOO) == "com.showheroes.do"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Local Odoo (demo)", "local.local-odoo-demo"),
        ("", "local.app"),
        ("(!!) ***", "local.app"),
        ("  --ERP--  ", "local.erp"),
        # capped at 40 chars, then re-trimmed of "-"
        ("a" * 39 + " b" + "c" * 10, "local." + "a" * 39),
        ("x" * 60, "local." + "x" * 40),
    ],
)
def test_derive_with_no_usable_host_is_local_slug(name: str, expected: str) -> None:
    assert derive_default_service_uri(
        None, "http://localhost:8069", ["http://127.0.0.1"], name
    ) == expected
    assert derive_default_service_uri(None, None, None, name) == expected


def test_with_clash_suffix() -> None:
    assert with_clash_suffix("com.x.y", set()) == "com.x.y"
    assert with_clash_suffix("com.x.y", {"com.x.z"}) == "com.x.y"
    assert with_clash_suffix("com.x.y", {"com.x.y"}) == "com.x.y-2"
    assert with_clash_suffix("com.x.y", {"com.x.y", "com.x.y-2"}) == "com.x.y-3"
    # The first free suffix wins, even with a gap above it.
    assert with_clash_suffix("com.x.y", {"com.x.y", "com.x.y-3"}) == "com.x.y-2"


def test_validate_default_service_uri() -> None:
    assert validate_default_service_uri("  Com.Example.API ") == "com.example.api"
    assert validate_default_service_uri("local.my-app") == "local.my-app"
    assert validate_default_service_uri("a." + "b" * 253) == "a." + "b" * 253
    for bad in (
        "single",
        "com.example api",
        "https://do.example.com",
        "com.example.",
        ".com.example",
        "com..example",
        "com.exa_mple",
        "",
        "a." + "b" * 254,
    ):
        with pytest.raises(ValueError, match="reverse-domain id"):
            validate_default_service_uri(bad)


def test_rank_apps_exact_default_tier() -> None:
    # A long URL match on the reverse-domain value, read as a bare host.
    url_app = _app("A-url", "com.example.do/very/long/path/prefix", "com.example.do")
    exact = _app("Z-exact", "https://do.example.com", default="com.example.do")
    disabled_exact = _app("B-off", default="com.example.do", enabled=False)
    other = _app("Other", "https://other.example.com", default="com.example.other")

    ranked = rank_apps([url_app, exact, disabled_exact, other], "  com.example.do ")
    # The exact default ranks first (above a longer URL match); the disabled
    # app is excluded even though its default is equal.
    assert [a.name for a in ranked] == ["Z-exact", "A-url"]

    # Equality is exact: a different case does not hit the tier.
    assert [a.name for a in rank_apps([exact], "COM.example.do")] == []
    # Apps without the attribute (plain doubles) keep the URL rule.
    assert [a.name for a in rank_apps([_app("Plain", "https://do.example.com")],
                                      "https://do.example.com/api")] == ["Plain"]

    # URL slots behave as before for the exact-tier app.
    assert [a.name for a in rank_apps([exact, other], "https://do.example.com/api")] == [
        "Z-exact"
    ]
    assert rank_apps([exact], "https://") == []
