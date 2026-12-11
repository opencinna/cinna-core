"""``clean_needs`` and the analyser's re-read rule. Pure, no DB."""
from types import SimpleNamespace

import pytest

from app.services.plugins.plugin_needs import (
    MAX_NEEDS,
    clean_needs,
    confirmed_bindings,
    is_server_name,
    parse_mcp_needs,
)
from app.services.plugins.plugin_snapshot_worker import _needs_reanalysis


def _server(name: str = "db", **extra: object) -> dict:
    return {"server": name, "transport": "http", "auth": "none", "headers": False, **extra}


def _components(**extra: object) -> dict:
    return {"credentials": [], "has_cinna_manifest": True, "repositories": [], "mcp": [], **extra}


def test_a_cinna_manifest_read_before_repositories_is_not_known_to_need_nothing() -> None:
    old = {"credentials": [], "has_cinna_manifest": True}
    assert clean_needs(old) is None
    assert clean_needs({"credentials": [], "has_cinna_manifest": False}) == {
        "repositories": [], "mcp": [],
    }
    assert clean_needs(_components()) == {"repositories": [], "mcp": []}


def test_mcp_entries_before_the_headers_flag_are_not_known_and_a_null_flag_is() -> None:
    legacy = {k: v for k, v in _server().items() if k != "headers"}
    assert clean_needs(_components(mcp=[legacy])) is None
    # Frozen needs and a bundle's carry no ``has_cinna_manifest``: kept as they are.
    assert clean_needs({"repositories": [], "mcp": [legacy]})["mcp"][0]["headers"] is None
    assert clean_needs(_components(mcp=[_server(headers=None)])) is not None


def test_reanalysis_requeues_mcp_entries_without_the_headers_key_only() -> None:
    legacy = {k: v for k, v in _server().items() if k != "headers"}
    assert _needs_reanalysis(_components(mcp=[legacy])) is True
    assert _needs_reanalysis(_components(mcp=[_server(headers=None)])) is False
    assert _needs_reanalysis(_components(mcp=[_server()])) is False
    assert _needs_reanalysis({**_components(mcp=[legacy]), "has_cinna_manifest": False}) is False


def test_mcp_needs_from_a_git_repository_are_bounded() -> None:
    entries = [
        _server("db"),
        _server("db"),  # twice
        _server(""),
        _server("   "),
        _server("x" * 101),
        _server("bad\nname"),
        _server("long", description="d" * 5000),
    ]
    entries += [_server(f"s{n}") for n in range(30)]
    servers = clean_needs({"repositories": [], "mcp": entries})["mcp"]
    names = [s["server"] for s in servers]
    assert len(servers) <= MAX_NEEDS
    assert names[0] == "db"
    assert names.count("db") == 1
    assert all(n.strip() and len(n) <= 100 and n.isprintable() for n in names)
    long = next((s for s in servers if s["server"] == "long"), None)
    assert long is None or long["description"] is None


def test_confirmed_bindings_need_an_exact_match_on_a_fixed_repository() -> None:
    needs = {
        "repositories": [
            {"role": "specs", "url": "https://github.com/acme/specs", "access": "write"},
            {"role": "shop", "url": None, "access": "read"},
        ],
        "mcp": [],
    }

    def shown(role: str, url: str, access: str) -> SimpleNamespace:
        return SimpleNamespace(role=role, url=url, access=access)

    exact = shown("specs", "https://GITHUB.com/acme/specs/", "write")
    assert confirmed_bindings(needs, [exact]) == {
        "specs": {"url": "https://github.com/acme/specs", "access": "write"}
    }
    for other in (
        shown("specs", "https://github.com/acme/specs", "read"),
        shown("shop", "https://github.com/acme/shop", "read"),
        shown("nope", "https://github.com/acme/specs", "write"),
        shown("specs", "nonsense", "write"),
    ):
        assert confirmed_bindings(needs, [other]) == {}
    assert confirmed_bindings(None, [exact]) == {}


@pytest.mark.parametrize(
    "name", ["a/b", "a\\b", "a#b", "a?b", "50%", "..", ".", "a\x00b", "a\tb"]
)
def test_a_server_name_that_would_change_a_url_path_is_refused(name: str) -> None:
    assert not is_server_name(name)
    assert is_server_name("my-server_1.v2")
    # New entries are dropped with a warning; frozen ones are ignored.
    entries, messages = parse_mcp_needs(
        [{"server": name}], {name: {}}, lambda *_: {"transport": "http", "auth": "none"}
    )
    assert entries == [] and len(messages) == 1
    kept = clean_needs({"repositories": [], "mcp": [_server(name), _server("ok")]})
    assert kept is not None and [m["server"] for m in kept["mcp"]] == ["ok"]


def test_a_headers_helper_counts_as_headers() -> None:
    describe = lambda *_: {"transport": "http", "auth": "none"}  # noqa: E731
    servers = {
        "a": {"type": "http", "url": "https://a.test/mcp", "headersHelper": "./auth.sh"},
        "b": {"type": "http", "url": "https://b.test/mcp"},
    }
    entries, _ = parse_mcp_needs(
        [{"server": "a", "description": "a"}, {"server": "b", "description": "b"}],
        servers,
        describe,
    )
    assert [e["headers"] for e in entries] == [True, False]
