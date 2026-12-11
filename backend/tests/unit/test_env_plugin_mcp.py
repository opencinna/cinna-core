"""A plugin's MCP servers in the container (plugin-requirements-cloud §5.6).

``core/server/plugin_staging.py`` gives the engines a copy of a plugin in which a
server that Cinna signs in to is the relay, or is left out.
``core/server/plugin_mcp.py`` is that relay: it passes requests on to Cinna, or
answers as a server with no tools. The container's paths are moved into a
scratch directory; Cinna is a mock transport.

Scenarios:
  1. The manifest: what is kept, where, and that the workspace doesn't see it
  2. The copy: only for plugins with such a server, every place a server may be
     declared in, nothing written in the workspace
  3. The copy's files: links, modes, names; renewed on a change, old ones removed
  4. A plugin that can't be copied is loaded as it is
  5. Both engines read the copy
  6. The relay: who may ask it, for what; what passes each way; streams
  7. The empty server, method by method; what an engine must never see
  8. A stream cut short answers for the server
  9. OpenCode starts afresh, once, after it was told there are no tools
"""
import asyncio
import json
import logging
import os
import shutil
import stat
import subprocess
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from core.server import github_access, plugin_mcp, plugin_staging
from core.server.adapters.claude_code_sdk_adapter import ClaudeCodeAdapter
from core.server.agent_env_service import AgentEnvService
from core.server.models import PluginManifest
from fastapi import FastAPI

LINK = "0f4a7c0e-6f0f-4a6c-9a3e-0d3f6a1b2c3d"
TOKEN = "env-s3cr3t"
REAL = {"type": "http", "url": "https://mcp.acme.test/mcp"}
OTHER = {"command": "node", "args": ["${CLAUDE_PLUGIN_ROOT}/run.js"]}
RELAY = {"type": "http", "url": f"http://127.0.0.1:8000/plugin-mcp/{LINK}/acme"}
PROXY = {"mode": "proxy", "link_id": LINK}
HIDDEN = {"mode": "hidden", "link_id": LINK}
SSE = {"content-type": "text/event-stream"}
CALL = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "echo"}}


@pytest.fixture(autouse=True)
def run_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    run = tmp_path / "run"
    monkeypatch.setattr(plugin_mcp, "STATE_FILE", run / "plugin_mcp.json")
    monkeypatch.setattr(plugin_staging, "STAGED_DIR", run / "plugins")
    monkeypatch.setattr(plugin_mcp, "_servers", None)
    monkeypatch.setattr(plugin_mcp, "_answered_empty", False)
    monkeypatch.setattr(plugin_mcp, "_answered_unsettled", False)
    monkeypatch.setattr(plugin_mcp, "_last_unsettled_restart", None)
    monkeypatch.setattr(plugin_mcp, "_empty_sessions", {})
    for name, value in {
        "AGENT_PORT": "8000",
        "AGENT_AUTH_TOKEN": TOKEN,
        "BACKEND_URL": "http://backend:8000",
        "ENV_ID": "env-1",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("AGENT_AUTH_TOKEN_FILE", raising=False)
    return run


@pytest.fixture
def service(tmp_path: Path) -> AgentEnvService:
    (tmp_path / "workspace").mkdir()
    return AgentEnvService(str(tmp_path / "workspace"))


def _plugin(service: AgentEnvService, name: str = "demo", **files: Any) -> Path:
    """A plugin in the workspace: ``files`` by path, as text or as JSON."""
    folder = service.plugins_dir / "market" / name
    for path, content in {
        ".claude-plugin/plugin.json": {"name": name},
        "skills/hi/SKILL.md": "hi",
        **files,
    }.items():
        file = folder / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content if isinstance(content, str) else json.dumps(content))
    return folder


def _entry(name: str = "demo", mcp: dict | None = None, **extra: Any) -> dict:
    entry = {
        "marketplace_name": "market",
        "plugin_name": name,
        "source": "bundle",
        "conversation_mode": True,
        "building_mode": True,
        "disabled": False,
        **extra,
    }
    return entry if mcp is None else {**entry, "mcp": mcp}


def _install(service: AgentEnvService, *entries: dict) -> None:
    """As ``POST /config/plugins`` does."""
    manifest = PluginManifest.model_validate({"plugins": list(entries)})
    plugin_mcp.store([entry.model_dump() for entry in manifest.plugins])
    service.install_plugins(manifest.model_dump())


def _paths(service: AgentEnvService, mode: str = "conversation") -> dict[str, Path]:
    return {
        p["plugin_name"]: Path(p["path"]) for p in service.get_active_plugins_for_mode(mode)
    }


def _tree(folder: Path) -> dict[str, tuple]:
    return {
        str(p.relative_to(folder)): (p.lstat().st_mode, p.lstat().st_mtime_ns)
        for p in folder.rglob("*")
    }


def _servers(folder: Path) -> dict:
    return json.loads((folder / ".mcp.json").read_text())


# ── 1. The manifest ─────────────────────────────────────────────────────────


def test_what_is_kept_of_the_manifest(
    service: AgentEnvService, run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _plugin(service)
    _plugin(service, "off")
    _install(
        service,
        _entry(mcp={"acme": PROXY, "x": {"mode": "odd", "link_id": LINK}, "y": {**PROXY, "link_id": "../"}}),
        _entry("off", mcp={"acme": PROXY}, disabled=True),
    )
    assert plugin_mcp.servers_of("market", "demo") == {"acme": PROXY}
    assert plugin_mcp.servers_of("market", "off") == {}
    state = run_dir / "plugin_mcp.json"
    assert stat.S_IMODE(state.stat().st_mode) == 0o600

    # The workspace says nothing of it, as ever.
    for name in ("manifest.json", "settings.json"):
        text = (service.plugins_dir / name).read_text()
        assert LINK not in text and '"mcp"' not in text

    # Env-core starts again before the backend has pushed anything.
    monkeypatch.setattr(plugin_mcp, "_servers", None)
    assert plugin_mcp.servers_of("market", "demo") == {"acme": PROXY}
    state.write_text("[]")
    monkeypatch.setattr(plugin_mcp, "_servers", None)
    assert plugin_mcp.servers_of("market", "demo") == {}

    # A core that doesn't know of it.
    _install(service, _entry())
    assert not state.exists()
    assert _paths(service)["demo"] == service.plugins_dir / "market" / "demo"


# ── 2. The copy ─────────────────────────────────────────────────────────────


def test_only_a_plugin_with_such_a_server_is_copied(
    service: AgentEnvService, run_dir: Path
) -> None:
    demo = _plugin(service, **{".mcp.json": {"mcpServers": {"acme": REAL, "node": OTHER}}})
    plain = _plugin(service, "plain", **{".mcp.json": {"mcpServers": {"acme": REAL}}})
    before = _tree(service.plugins_dir)
    _install(service, _entry(mcp={"acme": PROXY}), _entry("plain"))
    paths = _paths(service)
    assert paths["plain"] == plain
    copy = paths["demo"]
    assert copy.is_relative_to(run_dir) and copy.parts[-2:] == ("market", "demo")
    # The same name, so the same tools; the others as they were.
    assert _servers(copy) == {"mcpServers": {"acme": RELAY, "node": OTHER}}
    assert _paths(service, "building") == paths

    _install(service, _entry(mcp={"acme": HIDDEN}), _entry("plain"))
    hidden = _paths(service)["demo"]
    assert hidden != copy and _servers(hidden) == {"mcpServers": {"node": OTHER}}

    for name in ("manifest.json", "settings.json"):
        (service.plugins_dir / name).unlink()
    assert _tree(service.plugins_dir) == before
    assert _servers(demo) == {"mcpServers": {"acme": REAL, "node": OTHER}}


@pytest.mark.parametrize(
    ("files", "after"),
    [
        # A flat file, with a byte order mark.
        ({".mcp.json": "﻿" + json.dumps({"acme": REAL, "node": OTHER})},
         {".mcp.json": {"node": OTHER}}),
        # What an engine may or may not be able to read.
        ({".mcp.json": '{"mcpServers": {"acme": {}},}'}, {".mcp.json": None}),
        ({".mcp.json": "[]"}, {".mcp.json": None}),
        # In the plugin's manifest; in both, and in a file it names.
        ({".claude-plugin/plugin.json": {"name": "d", "mcpServers": {"acme": REAL}}},
         {".claude-plugin/plugin.json": {"name": "d", "mcpServers": {}}}),
        ({".mcp.json": {"mcpServers": {"acme": REAL}},
          ".claude-plugin/plugin.json": {"mcpServers": "./conf/servers.json"},
          "conf/servers.json": {"mcpServers": {"acme": REAL, "node": OTHER}}},
         {".mcp.json": {"mcpServers": {}},
          ".claude-plugin/plugin.json": {"mcpServers": "./conf/servers.json"},
          "conf/servers.json": {"mcpServers": {"node": OTHER}}}),
        ({".claude-plugin/plugin.json": {"mcpServers": "${CLAUDE_PLUGIN_ROOT}/s.json"},
          "s.json": {"acme": REAL}},
         {"s.json": {}}),
        # A list; what is outside the plugin or isn't there is dropped.
        ({".claude-plugin/plugin.json": {"mcpServers": [
            {"acme": REAL, "node": OTHER}, "./s.json", "../other/s.json", "/etc/passwd",
            "./none.json", "./pack.mcpb", 7]},
          "s.json": {"mcpServers": {"acme": REAL}}, "pack.mcpb": "zip",
          "../other/s.json": {"acme": REAL}},
         {".claude-plugin/plugin.json": {"mcpServers": [{"node": OTHER}, "./s.json", "./pack.mcpb"]},
          "s.json": {"mcpServers": {}}}),
        ({".claude-plugin/plugin.json": {"name": "d", "mcpServers": "../x.json"}},
         {".claude-plugin/plugin.json": {"name": "d"}}),
    ],
)
def test_a_hidden_server_is_nowhere_in_the_copy(
    service: AgentEnvService, files: dict, after: dict
) -> None:
    _plugin(service, **files)
    _install(service, _entry(mcp={"acme": HIDDEN}))
    copy = _paths(service)["demo"]
    for path, expected in after.items():
        if expected is None:
            assert not (copy / path).exists()
        else:
            assert json.loads((copy / path).read_text()) == expected
    for file in copy.rglob("*.json"):
        assert "acme.test" not in file.read_text()


def test_a_server_may_have_any_printable_name(service: AgentEnvService) -> None:
    for name in ("mcpServers", "My Server", "ünï;co&de"):
        _plugin(service, **{".mcp.json": {"mcpServers": {name: REAL}}})
        _install(service, _entry(mcp={name: PROXY}))
        (server,) = _servers(_paths(service)["demo"])["mcpServers"].values()
        assert server["url"].isascii() and " " not in server["url"]
        # And the relay knows it again.
        _, r = asyncio.run(_ask(lambda _: httpx.Response(202), url=server["url"]))
        assert r.status_code == 202


# ── 3. The copy's files ─────────────────────────────────────────────────────


def test_links_never_lead_out_of_the_plugin(
    service: AgentEnvService, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("secret")
    (outside / ".mcp.json").write_text(json.dumps({"mcpServers": {"acme": REAL}}))
    folder = _plugin(service, **{"lib/real.json": {"mcpServers": {"acme": REAL}}})
    for link, target in {
        ".mcp.json": "lib/real.json",
        "skills/hi/ok": "../../lib",
        "absolute": str(outside / "secret"),
        "inside-absolute": str(folder / "lib"),
        "up": "../../../../outside",
        "round": f"../../market/{folder.name}/../../../../outside",
        "loop": "loop",
        "top": ".",
        "sneaky": "top/../../../../outside",
        "nowhere": "missing",
    }.items():
        (folder / link).symlink_to(target)
    os.mkfifo(folder / "pipe")
    _install(service, _entry(mcp={"acme": PROXY}))
    copy = _paths(service)["demo"]
    assert (copy / "skills/hi/ok").is_symlink() and (copy / "skills/hi/ok/real.json").is_file()
    # Every link is a link: one that leaves the plugin is absolute, one into it
    # relative to the copy. Nothing is followed.
    assert not os.path.lexists(copy / "pipe")
    for leaving in ("absolute", "up", "round", "sneaky"):
        assert (copy / leaving).is_symlink(), leaving
        assert os.path.isabs(os.readlink(copy / leaving)), leaving
    assert os.path.realpath(copy / "up") == os.path.realpath(outside)
    assert os.path.realpath(copy / "absolute") == os.path.realpath(outside / "secret")
    assert not os.path.isabs(os.readlink(copy / "inside-absolute"))
    assert (copy / "inside-absolute/real.json").is_file()
    assert os.path.realpath(copy / "inside-absolute").startswith(os.path.realpath(copy))
    # The link was replaced, not written through.
    assert not (copy / ".mcp.json").is_symlink()
    assert _servers(copy) == {"mcpServers": {"acme": RELAY}}
    for real in (copy, folder):
        assert json.loads((real / "lib/real.json").read_text()) == {"mcpServers": {"acme": REAL}}
    assert (folder / ".mcp.json").is_symlink()


def test_a_virtualenv_keeps_its_links(service: AgentEnvService) -> None:
    folder = _plugin(service, **{".mcp.json": {"mcpServers": {"acme": REAL}}})
    (folder / ".venv/bin").mkdir(parents=True)
    (folder / ".venv/bin/python3").symlink_to("/usr/bin/env")
    (folder / ".venv/bin/python").symlink_to("python3")
    _install(service, _entry(mcp={"acme": PROXY}))
    copy = _paths(service)["demo"]
    assert os.readlink(copy / ".venv/bin/python3") == "/usr/bin/env"
    assert os.readlink(copy / ".venv/bin/python") == "python3"


def test_a_manifest_that_is_a_link_out_is_not_read(
    service: AgentEnvService, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "mcp.json").write_text(json.dumps({"mcpServers": {"acme": REAL}}))
    (outside / "plugin.json").write_text(json.dumps({"mcpServers": {"acme": REAL}}))
    folder = _plugin(service)
    (folder / ".mcp.json").symlink_to(outside / "mcp.json")
    (folder / ".claude-plugin/plugin.json").unlink()
    (folder / ".claude-plugin/plugin.json").symlink_to(outside / "plugin.json")
    _install(service, _entry(mcp={"acme": PROXY}))
    copy = _paths(service)["demo"]
    assert not os.path.lexists(copy / ".mcp.json")
    assert not os.path.lexists(copy / ".claude-plugin/plugin.json")
    assert "acme" in (outside / "mcp.json").read_text()  # Not rewritten through.
    assert "acme" in (outside / "plugin.json").read_text()


def test_a_plugin_whose_folder_is_a_link_is_not_followed(
    service: AgentEnvService, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    folder = _plugin(service, **{".mcp.json": {"mcpServers": {"acme": REAL}}})
    _install(service, _entry(mcp={"acme": PROXY}))
    shutil.move(folder, tmp_path / "moved")
    folder.symlink_to(tmp_path / "moved")
    assert _paths(service) == {}
    assert "market/demo is not loaded" in caplog.text
    # Nor is a path that only settings.json knows.
    folder.unlink()
    shutil.move(tmp_path / "moved", folder)
    settings = service.plugins_dir / "settings.json"
    settings.write_text(settings.read_text().replace(str(folder), str(tmp_path)))
    assert _paths(service) == {}


def test_scripts_in_the_copy_work(service: AgentEnvService) -> None:
    folder = _plugin(
        service,
        **{
            ".mcp.json": {"mcpServers": {"acme": REAL}},
            "bin/run.sh": '#!/bin/sh\ncat "$(dirname "$0")/../data/x"\n',
            "data/x": "data",
            ".git/config": "[core]",
            "locked/x": "x",
        },
    )
    (folder / "bin/run.sh").chmod(0o755)
    (folder / "locked").chmod(0o555)
    try:
        _install(service, _entry(mcp={"acme": PROXY}))
        copy = _paths(service)["demo"]
    finally:
        (folder / "locked").chmod(0o755)
    ran = subprocess.run([copy / "bin/run.sh"], capture_output=True, check=True)
    assert ran.stdout == b"data"
    assert (copy / "locked/x").read_text() == "x"
    assert not (copy / ".git").exists()


def test_a_copy_is_renewed_on_a_change_and_old_ones_go(
    service: AgentEnvService, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _plugin(service, **{".mcp.json": {"mcpServers": {"acme": REAL}}})
    entry = _entry(mcp={"acme": PROXY})
    _install(service, entry)
    first = _paths(service)["demo"]
    inode = (first / ".mcp.json").stat().st_ino
    assert _paths(service)["demo"] == first
    assert (first / ".mcp.json").stat().st_ino == inode  # Not made again.

    (folder / "skills/hi/SKILL.md").write_text("changed")
    second = _paths(service)["demo"]
    assert second != first and (second / "skills/hi/SKILL.md").read_text() == "changed"
    assert first.is_dir()  # A turn may still be using it.

    old = plugin_staging.KEEP_UNUSED_SECONDS + 60
    generation = first.parent.parent
    os.utime(generation, (generation.stat().st_mtime - old,) * 2)
    left_over = plugin_staging.STAGED_DIR / f"{plugin_staging._BUILDING}x"
    left_over.mkdir()
    os.utime(left_over, (left_over.stat().st_mtime - old,) * 2)
    _paths(service)
    assert [g.name for g in plugin_staging.STAGED_DIR.iterdir()] == [second.parent.parent.name]

    # A copy in use isn't old, and the other mode's is in use too.
    os.utime(second.parent.parent, (0, 0))
    _install(service, _entry(mcp={"acme": PROXY}, building_mode=False))
    assert _paths(service, "building") == {}
    assert _paths(service)["demo"] == second
    assert second.is_dir()

    # Signed out of, uninstalled, or switched off: no copy is asked for.
    monkeypatch.setattr(plugin_staging, "KEEP_UNUSED_SECONDS", -1.0)
    _install(service, _entry())
    assert _paths(service)["demo"] == folder
    assert list(plugin_staging.STAGED_DIR.iterdir()) == []


# ── 4. One that can't be copied ─────────────────────────────────────────────


def test_a_plugin_that_cannot_be_copied_is_loaded_as_it_is(
    service: AgentEnvService,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    folder = _plugin(service, **{".mcp.json": {"mcpServers": {"acme": REAL}}})
    _plugin(service, "plain")
    _install(service, _entry(mcp={"acme": HIDDEN}), _entry("plain"))
    real = plugin_staging._copy

    def full(*args: Any) -> None:
        real(*args)
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as broken:
        broken.setattr(plugin_staging, "_copy", full)
        paths = _paths(service)
        assert set(paths) == {"demo", "plain"} and paths["demo"] == folder.resolve()
        assert list(plugin_staging.STAGED_DIR.iterdir()) == []
        assert "market/demo is loaded as it is" in caplog.text
    (folder / ".claude-plugin/plugin.json").write_text("{")
    assert _paths(service)["demo"] == folder.resolve()
    (folder / ".claude-plugin/plugin.json").write_text("{}")
    assert _paths(service)["demo"] != folder.resolve()


# ── 5. The engines ──────────────────────────────────────────────────────────


def test_both_engines_read_the_copy(service: AgentEnvService) -> None:
    _plugin(service, **{".mcp.json": {"mcpServers": {"acme": REAL, "gone": REAL}}, "commands/go.md": "x"})
    _install(service, _entry(mcp={"acme": PROXY, "gone": HIDDEN}))
    copy = _paths(service)["demo"]

    made = service.get_opencode_plugin_artifacts("conversation")
    assert made["mcp_servers"] == {
        "plugin_market_demo_acme": {"type": "remote", "url": RELAY["url"], "enabled": True}
    }
    assert made["skill_dirs"] == [copy / "skills"]
    assert made["command_files"] == [copy / "commands/go.md"]

    adapter = ClaudeCodeAdapter.__new__(ClaudeCodeAdapter)
    adapter.agent_env_service = service
    loaded = adapter._loadable_plugins(service.get_active_plugins_for_mode("conversation"))
    assert loaded == [{"type": "local", "path": str(copy)}]

    # What a person sees is the workspace's.
    (skill,) = service.build_skills_index()["skills"]
    assert skill["path"].startswith("plugins/market/demo/skills/hi")


# ── 6. The relay ────────────────────────────────────────────────────────────

Handler = Callable[[httpx.Request], httpx.Response]


async def _ask(
    handler: Handler,
    method: str = "POST",
    *,
    url: str = RELAY["url"],
    peer: str = "127.0.0.1",
    headers: dict[str, str] | None = None,
    **kwargs: Any,
) -> tuple[list[httpx.Request], httpx.Response]:
    """One request of an engine, and what reached Cinna."""
    asked: list[httpx.Request] = []

    def cinna(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return handler(request)

    app = FastAPI()
    app.include_router(plugin_mcp.router)
    if method == "POST" and "content" not in kwargs:
        kwargs.setdefault("json", CALL)
    transport = httpx.ASGITransport(app, client=(peer, 1))
    with pytest.MonkeyPatch.context() as patched:
        real = httpx.AsyncClient(transport=httpx.MockTransport(cinna))
        patched.setattr(plugin_mcp, "_client", lambda: real)
        async with httpx.AsyncClient(transport=transport) as engine:
            answer = await engine.request(method, url, headers=headers, **kwargs)
        assert real.is_closed or not asked
    return asked, answer


def _never(request: httpx.Request) -> httpx.Response:
    raise AssertionError("Cinna was asked")


@pytest.fixture
def relay() -> None:
    plugin_mcp.store([_entry(mcp={"acme": PROXY, "gone": HIDDEN})])


@pytest.mark.usefixtures("relay")
def test_who_may_ask_the_relay() -> None:
    def status(**kwargs: Any) -> int:
        return asyncio.run(_ask(_never, **kwargs))[1].status_code

    for peer in ("172.18.0.9", "10.0.0.1", "::ffff:172.18.0.9", "nonsense", ""):
        # Whatever it says about itself.
        assert status(peer=peer, headers={"x-forwarded-for": "127.0.0.1"}) == 403
    for headers in (
        {"host": "evil.test:8000"},
        {"host": "127.0.0.1.evil.test"},
        {"host": "[::1"},
        {"origin": "http://127.0.0.1:8000"},
        {"origin": "null"},
    ):
        assert status(headers=headers) == 403
    base = f"http://127.0.0.1:8000/plugin-mcp/{LINK}"
    other = LINK.replace("0f4a", "1f4a")
    for url in (f"{base}/nope", base.replace(LINK, other) + "/acme"):
        assert status(url=url) == 404
    for url in (f"{base}/acme/x", f"{base}/..%2Facme", f"{base}/"):
        assert status(url=url) == 404
    assert status(method="PUT") == 405
    assert status(content=b"x" * (plugin_mcp.MAX_REQUEST_BYTES + 1)) == 413
    for peer in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        for host in ("localhost:8000", "127.0.0.1:8000", "[::1]:8000"):
            asked, r = asyncio.run(
                _ask(lambda _: httpx.Response(202), peer=peer, headers={"host": host})
            )
            assert r.status_code == 202 and len(asked) == 1


@pytest.mark.usefixtures("relay")
def test_what_passes(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    caplog.set_level(logging.DEBUG)
    result = {"jsonrpc": "2.0", "id": 1, "result": {}}

    def answer(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=result, headers={"mcp-session-id": "s", "set-cookie": "a=b"}
        )

    (asked,), r = asyncio.run(
        _ask(
            answer,
            headers={
                "accept": "application/json",
                "mcp-session-id": "s",
                "mcp-method": "tools/call",
                "authorization": "Bearer mine",
                "cookie": "c=d",
            },
        )
    )
    assert r.json() == result and r.headers["mcp-session-id"] == "s"
    assert "set-cookie" not in r.headers
    assert str(asked.url) == f"http://backend:8000/api/v1/agent/plugin-mcp/{LINK}/acme"
    assert json.loads(asked.content) == CALL
    assert asked.headers["authorization"] == f"Bearer {TOKEN}"
    assert asked.headers["x-agent-env-id"] == "env-1"
    assert asked.headers["mcp-session-id"] == "s" and asked.headers["mcp-method"] == "tools/call"
    assert "cookie" not in asked.headers
    assert TOKEN not in caplog.text and TOKEN not in str(r.headers) + r.text
    # The token as it is now.
    monkeypatch.setenv("AGENT_AUTH_TOKEN", "newer")
    (asked,), _ = asyncio.run(_ask(answer))
    assert asked.headers["authorization"] == "Bearer newer"

    for method in ("GET", "DELETE"):
        (asked,), r = asyncio.run(_ask(answer, method))
        assert (asked.method, asked.content, r.status_code) == (method, b"", 200)
    # What the server itself says of a request.
    for status in (202, 400, 404, 405, 429):
        _, r = asyncio.run(_ask(lambda _, s=status: httpx.Response(s)))
        assert r.status_code == status


class Parts(httpx.AsyncByteStream):
    def __init__(self, *parts: bytes | Exception) -> None:
        self.parts, self.sent, self.closed = parts, 0, False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for part in self.parts:
            if isinstance(part, Exception):
                raise part
            self.sent += 1
            yield part

    async def aclose(self) -> None:
        self.closed = True


def _drive(parts: httpx.AsyncByteStream, body: Any = CALL) -> list[bytes]:
    """The events of ``_events``, as they come."""

    async def collect() -> list[bytes]:
        answer = httpx.Response(200, headers=SSE, stream=parts)
        ids = plugin_mcp._request_ids(json.dumps(body).encode() if body else b"")
        return [event async for event in plugin_mcp._events(answer, ids)]

    return asyncio.run(collect())


def test_a_stream_passes_event_by_event() -> None:
    first, second = b"event: message\ndata: {\"method\": \"x\"}\n\n", b": ping\r\n\r\n"
    last = b'data: {"jsonrpc":"2.0","id":1,\ndata: "result":{}}\n\n'
    whole = first + second + last

    async def scenario() -> None:
        parts = Parts(first, last)
        answer = httpx.Response(200, headers=SSE, stream=parts)
        events = plugin_mcp._events(answer, {1})
        # Not held back until the next one.
        assert (await anext(events), parts.sent) == (first, 1)
        assert [e async for e in events] == [last]

    asyncio.run(scenario())
    assert _drive(Parts(whole)) == [first, second, last]
    assert _drive(Parts(*(whole[i : i + 1] for i in range(len(whole))))) == [first, second, last]


@pytest.mark.usefixtures("relay")
def test_a_stream_is_let_go_of() -> None:
    parts = Parts(b'data: {"jsonrpc":"2.0","id":1,"result":{}}\n\n')
    _, r = asyncio.run(_ask(lambda _: httpx.Response(200, headers=SSE, stream=parts)))
    assert r.headers["content-type"] == "text/event-stream"
    assert r.text.count("data:") == 1 and parts.closed


@pytest.mark.usefixtures("relay")
def test_an_engine_that_hangs_up_is_not_waited_for() -> None:
    """Before the answer, and in the middle of a stream."""

    async def scenario(streaming: bool) -> None:
        asked, forever, gone = asyncio.Event(), asyncio.Event(), asyncio.Event()
        let_go = False

        class Endless(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield b": hi\n\n"
                await forever.wait()

            async def aclose(self) -> None:
                nonlocal let_go
                let_go = True

        async def cinna(_: httpx.Request) -> httpx.Response:
            asked.set()
            if not streaming:
                try:
                    await forever.wait()
                finally:
                    nonlocal let_go
                    let_go = True
            return httpx.Response(200, headers=SSE, stream=Endless())

        first = True

        async def receive() -> dict:
            nonlocal first
            if first:
                first = False
                body = json.dumps(CALL).encode()
                return {"type": "http.request", "body": body, "more_body": False}
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            if message.get("body"):
                gone.set()

        app = FastAPI()
        app.include_router(plugin_mcp.router)
        path = f"/plugin-mcp/{LINK}/acme"
        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1", "method": "POST", "path": path, "raw_path": path.encode(),
            "root_path": "", "scheme": "http", "query_string": b"",
            "headers": [(b"host", b"127.0.0.1:8000")], "client": ("127.0.0.1", 1),
            "server": ("127.0.0.1", 8000),
        }
        with pytest.MonkeyPatch.context() as patched:
            client = httpx.AsyncClient(transport=httpx.MockTransport(cinna))
            patched.setattr(plugin_mcp, "_client", lambda: client)
            task = asyncio.create_task(app(scope, receive, send))
            await asyncio.wait_for(asked.wait(), 5)
            if not streaming:
                gone.set()
            await asyncio.wait_for(task, 5)
        assert let_go and client.is_closed

    asyncio.run(scenario(False))
    asyncio.run(scenario(True))


# ── 7. The empty server ─────────────────────────────────────────────────────


def _refuse(
    status: int = 403, message: str | None = "Not now.", code: str = "unavailable"
) -> Handler:
    def handler(_: httpx.Request) -> httpx.Response:
        if message is None:
            return httpx.Response(status, text="<html>")
        return httpx.Response(
            status,
            json={"code": code, "message": message},
            headers={"x-cinna-plugin-mcp": "refused"},
        )

    return handler


def _rpc(method: str, request_id: Any = 1, **params: Any) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}


@pytest.mark.usefixtures("relay")
def test_the_empty_server_method_by_method() -> None:
    def ask(body: Any) -> httpx.Response:
        return asyncio.run(_ask(_refuse(), json=body))[1]

    r = ask(_rpc("initialize", 0, protocolVersion="2025-03-26"))
    assert r.status_code == 200 and r.headers["content-type"] == "application/json"
    result = r.json()["result"]
    assert r.json()["id"] == 0 and result["protocolVersion"] == "2025-03-26"
    assert result["capabilities"] == {"tools": {}} and result["serverInfo"]["name"] == "acme"
    assert r.headers["mcp-session-id"].startswith("cinna-empty-")  # Not from Cinna.
    assert ask({"jsonrpc": "2.0", "id": 1, "method": "initialize"}).json()["result"]["protocolVersion"]

    note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    reply = {"jsonrpc": "2.0", "id": 5, "result": {}}
    for message in (note, reply, [note, reply]):
        r = ask(message)
        assert (r.status_code, r.content) == (202, b"")
    assert ask(_rpc("ping", "p")).json() == {"jsonrpc": "2.0", "id": "p", "result": {}}
    assert ask(_rpc("tools/list")).json()["result"] == {"tools": []}
    assert ask(_rpc("tools/call", name="x")).json()["result"] == {
        "content": [{"type": "text", "text": "Not now."}],
        "isError": True,
    }
    for method in ("resources/list", "server/discover", "nonsense"):
        assert ask(_rpc(method)).json()["error"]["code"] == -32601
    batch = ask([_rpc("ping", 1), note, _rpc("tools/list", 2)]).json()
    assert [answer["id"] for answer in batch] == [1, 2]
    r = asyncio.run(_ask(_refuse(), content=b"{"))[1]
    assert r.status_code == 400 and r.json()["error"]["code"] == -32700
    for odd in (1, "x", [1]):
        assert ask(odd).status_code == 200
    r = asyncio.run(_ask(_refuse(), "GET"))[1]
    assert r.status_code == 405
    assert asyncio.run(_ask(_refuse(), "DELETE"))[1].status_code == 200


def _unreachable(_: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("no")


@pytest.mark.usefixtures("relay")
@pytest.mark.parametrize(
    ("handler", "says"),
    [
        (_refuse(403), "Not now."),
        (_refuse(401), "Not now."),
        (_refuse(404), "Not now."),
        (_refuse(429), "Not now."),
        (_refuse(502), "Not now."),
        # Not Cinna's own words: something between, or the server itself.
        (_refuse(401, None), "Cinna could not reach"),
        (_refuse(403, None), "Cinna could not reach"),
        (_refuse(504, None), "Cinna could not reach"),
        (_refuse(403, ""), "Cinna could not reach"),
        (_unreachable, "Cinna could not reach"),
        (lambda _: httpx.Response(200, stream=Parts(b"{", httpx.ReadError("x"))),
         "Cinna could not reach"),
    ],
)
def test_an_engine_never_sees_a_refusal(handler: Handler, says: str) -> None:
    _, r = asyncio.run(_ask(handler))
    assert r.status_code == 200 and "www-authenticate" not in r.headers
    result = r.json()["result"]
    assert result["isError"] and result["content"][0]["text"].startswith(says)


@pytest.mark.usefixtures("relay")
def test_no_token_or_no_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    hidden = RELAY["url"].replace("/acme", "/gone")
    _, r = asyncio.run(_ask(_never, url=hidden, json=_rpc("tools/list")))
    assert r.json()["result"] == {"tools": []}
    assert not plugin_mcp.take_answered_empty()  # It stays that way.
    monkeypatch.delenv("AGENT_AUTH_TOKEN")
    _, r = asyncio.run(_ask(_never))
    assert r.json()["result"]["isError"]


# ── 8. A stream cut short ───────────────────────────────────────────────────


def test_a_request_left_without_an_answer_gets_one() -> None:
    """OpenCode would wait for it for ever."""
    note = b'data: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n'
    done = b'data: {"jsonrpc":"2.0","id":1,"result":{}}\n\n'
    cut = b"\n: cinna-plugin-mcp cut\n\n"

    def lost(*parts: bytes | Exception, body: Any = CALL) -> list[Any]:
        """The ids answered for, after what passed."""
        events = _drive(Parts(*parts), body)
        passed = [e for e in events if b"-32000" not in e]
        own = events[len(passed) :]
        assert not any(b"cinna-plugin-mcp" in e or b"half" in e for e in passed)
        return [json.loads(e.split(b"data: ")[1])["id"] for e in own]

    assert lost(note, cut) == [1]
    assert lost(note, b'data: {"half', cut) == [1]
    assert lost(note, httpx.ReadError("x")) == [1]
    assert lost(note, b"data: half", httpx.ReadError("x")) == [1]
    assert lost(note) == [1]
    assert lost() == [1]
    assert lost(done, cut) == []
    assert lost(note, done) == []
    # The server's own request of that id isn't the answer.
    assert lost(b'data: {"jsonrpc":"2.0","id":1,"method":"ping"}\n\n') == [1]
    # Nothing waits for it.
    assert lost(note, cut, body=None) == []
    assert lost(note, cut, body={"jsonrpc": "2.0", "method": "x"}) == []
    assert sorted(lost(done, cut, body=[_rpc("a", 1), _rpc("b", 2), _rpc("c", 3)])) == [2, 3]
    # The engine may ask for the rest of a stream with ids, unless Cinna cut it.
    with_id = b"id: 1\n" + note
    assert lost(with_id) == []
    assert lost(with_id, cut) == [1]


def test_an_event_without_an_end_is_not_kept_for_ever(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plugin_mcp, "MAX_ANSWER_BYTES", 100)
    parts = Parts(*[b"x" * 60] * 10)
    (event,) = _drive(parts)
    assert b"-32000" in event and parts.sent == 2


# ── 9. Afterwards ───────────────────────────────────────────────────────────


@pytest.mark.usefixtures("relay")
def test_an_engine_told_of_no_tools_starts_afresh(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.server import routes
    from core.server.adapters.opencode_sdk_adapter import OpenCodeAdapter
    from core.server.models import ChatRequest
    from core.server.sdk_manager import SDKManager

    manager = SDKManager()
    adapter = OpenCodeAdapter.__new__(OpenCodeAdapter)
    adapter._restart_wanted = False
    manager._adapters = {"conversation": adapter, "building": object()}  # type: ignore[dict-item]
    monkeypatch.setattr(routes, "sdk_manager", manager)

    def turn(state: dict | None) -> bool:
        """A turn; whether the engine is to start afresh."""
        adapter._restart_wanted = False
        asyncio.run(routes._reopen_plugin_mcp(ChatRequest(message="x", session_state=state)))
        return adapter._restart_wanted

    is_open = {"plugin_mcp_open": True}
    assert not turn(is_open)
    # A refused call isn't in the list of tools.
    asyncio.run(_ask(_refuse(), json=_rpc("tools/call")))
    asyncio.run(_ask(_refuse(), "GET"))
    assert not turn(is_open)
    for asked in (_rpc("initialize"), _rpc("tools/list"), [_rpc("tools/list")]):
        asyncio.run(_ask(_refuse(), json=asked))
        assert not turn(None)
        assert not turn({})  # Somebody else's again.
        assert turn(is_open)
        assert not turn(is_open)


def test_signing_in_changes_what_opencode_is_started_with(
    service: AgentEnvService, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.server import routes

    monkeypatch.setattr(routes, "agent_env_service", service)
    _plugin(service)
    seen, plugins = [], []
    for mcp in (None, {"acme": HIDDEN}, {"acme": PROXY}, {"acme": PROXY}):
        _install(service, _entry(mcp=mcp))
        seen.append(routes._plugin_mcp_signature())
        plugins.append(routes._active_plugin_signature())
    assert seen[0] != seen[1] != seen[2] == seen[3]
    # It is not the plugins': a turn under way is not stopped for it.
    assert plugins[0] == plugins[1] == plugins[2] == plugins[3]


def test_a_sign_in_change_only_asks_for_a_restart_when_idle(
    service: AgentEnvService, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.server import routes

    monkeypatch.setattr(routes, "agent_env_service", service)
    monkeypatch.setattr(routes, "github_access", type("G", (), {"apply": lambda *_: None}))
    calls: list[str] = []

    class Manager:
        async def stop_opencode_servers(self) -> list[str]:
            calls.append("stop")
            return []

        def restart_opencode_when_idle(self) -> None:
            calls.append("idle")

    monkeypatch.setattr(routes, "sdk_manager", Manager())
    _plugin(service)

    def push(mcp: dict | None) -> None:
        manifest = PluginManifest.model_validate({"plugins": [_entry(mcp=mcp)]})
        asyncio.run(routes.install_plugins(manifest))

    push({"acme": HIDDEN})
    monkeypatch.setattr(service, "install_plugins", lambda manifest: [])  # Files as they are.
    calls.clear()
    push({"acme": HIDDEN})
    assert calls == []
    push({"acme": PROXY})  # Signed in: only when idle.
    assert calls == ["idle"]


def test_the_run_directory_is_the_one_outside_the_workspace() -> None:
    assert github_access.RUN_DIR == Path("/run/cinna")


# ── 10. Review fixes ────────────────────────────────────────────────────────


@pytest.mark.usefixtures("relay")
def test_only_a_closed_server_restarts_opencode_every_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(plugin_mcp.time, "monotonic", lambda: now[0])
    init = _rpc("initialize")
    asyncio.run(_ask(_refuse(403, code="unavailable"), json=init))
    assert plugin_mcp.take_answered_empty()
    for refusal in (
        _refuse(403, code="sign_in"),
        _refuse(429, code="busy"),
        _refuse(502, code="unreachable"),
        _unreachable,
    ):
        now[0] += plugin_mcp.SOFT_RESTART_SECONDS  # Whatever came before.
        asyncio.run(_ask(refusal, json=init))
        assert plugin_mcp.take_answered_empty()  # The first one.
        for _ in range(3):  # A dead server, turn after turn.
            now[0] += 60
            asyncio.run(_ask(refusal, json=init))
            assert not plugin_mcp.take_answered_empty()
    now[0] += plugin_mcp.SOFT_RESTART_SECONDS
    asyncio.run(_ask(_refuse(502, code="unreachable"), json=init))
    assert plugin_mcp.take_answered_empty()
    # A closed server doesn't wait for the time.
    asyncio.run(_ask(_refuse(403, code="unavailable"), json=init))
    assert plugin_mcp.take_answered_empty()


def _adapter() -> Any:
    from core.server.adapters.opencode_sdk_adapter import OpenCodeAdapter

    adapter = OpenCodeAdapter.__new__(OpenCodeAdapter)
    adapter._restart_wanted = True
    adapter._runs = {}
    adapter._mode = "conversation"
    stopped: list[int] = []

    async def stop() -> bool:
        stopped.append(1)
        return True

    adapter.stop = stop  # type: ignore[method-assign]
    adapter.stopped = stopped  # type: ignore[attr-defined]
    return adapter


def test_a_restart_waits_for_the_other_turns_and_parked_questions() -> None:
    from types import SimpleNamespace

    adapter = _adapter()
    adapter._turns_under_way = 2  # Another turn is inside its start.
    asyncio.run(adapter._restart_if_wanted())
    assert not adapter.stopped and adapter._restart_wanted
    adapter._turns_under_way = 1
    adapter._runs = {"s": SimpleNamespace(
            streaming=False, pending_question=("r", []), question_at=time.monotonic()
        )}
    asyncio.run(adapter._restart_if_wanted())  # A parked question would go.
    asyncio.run(adapter._restart_if_wanted(answering_question=True))
    assert not adapter.stopped and adapter._restart_wanted
    adapter._runs = {}
    asyncio.run(adapter._restart_if_wanted())
    assert adapter.stopped == [1] and not adapter._restart_wanted


def test_a_turn_counts_from_before_the_engine_starts_to_its_end() -> None:
    adapter = _adapter()
    adapter._restart_wanted = False
    adapter._turns_under_way = 0
    seen: list[int] = []
    adapter._resolve_mode = lambda mode: None  # type: ignore[method-assign]
    adapter._turn_metadata = lambda started_at: {}  # type: ignore[method-assign]
    adapter._error_metadata = lambda run, started_at: {}  # type: ignore[method-assign]

    async def ensure() -> bool:
        seen.append(adapter._turns_under_way)
        raise RuntimeError("boom")

    adapter._ensure_process = ensure  # type: ignore[method-assign]

    async def turn() -> None:
        async for _ in adapter._stream_turn(
            "x", None, None, None, "conversation", None, False, None, 0.0
        ):
            pass

    asyncio.run(turn())
    assert seen == [1] and adapter._turns_under_way == 0

    async def cancelled() -> None:
        async def hang() -> bool:
            seen.append(adapter._turns_under_way)
            await asyncio.sleep(60)
            return True

        adapter._ensure_process = hang  # type: ignore[method-assign]
        task = asyncio.ensure_future(turn())
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(cancelled())
    assert seen[-1] == 1 and adapter._turns_under_way == 0


def test_the_message_that_answers_a_question_does_not_restart() -> None:
    from types import SimpleNamespace

    adapter = _adapter()
    adapter._turns_under_way = 0
    adapter._runs = {
        "s1": SimpleNamespace(
            streaming=False, pending_question=("r", []), generation=0, question_at=time.monotonic()
        )
    }
    adapter._generation = 0
    adapter._resolve_mode = lambda mode: None  # type: ignore[method-assign]
    adapter._turn_metadata = lambda started_at: {}  # type: ignore[method-assign]
    adapter._error_metadata = lambda run, started_at: {}  # type: ignore[method-assign]

    async def ensure() -> bool:
        raise RuntimeError("stop here")

    adapter._ensure_process = ensure  # type: ignore[method-assign]

    async def turn() -> None:
        async for _ in adapter._stream_turn(
            "yes", "s1", None, None, "conversation", None, False, None, 0.0
        ):
            pass

    asyncio.run(turn())
    assert not adapter.stopped and adapter._restart_wanted


def test_a_sign_in_change_does_not_stop_a_turn_under_way(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tool approval after a sign-in lapsed doesn't stop OpenCode either."""
    import inspect

    from core.server import routes

    source = inspect.getsource(routes.install_plugins)
    assert "_plugin_mcp_signature() != mcp_before" in source
    assert "restart_opencode_when_idle" in source


@pytest.mark.usefixtures("relay")
def test_a_deeply_nested_message_is_not_the_end_of_the_stream() -> None:
    deep = b"[" * 200000
    assert plugin_mcp._request_ids(deep) == set()
    assert plugin_mcp._answered(b"data: " + deep + b"\n\n") == set()
    assert not plugin_mcp._asks_for_tools_body(deep) if hasattr(
        plugin_mcp, "_asks_for_tools_body"
    ) else not plugin_mcp._asks(deep, ("initialize",))
    # A request waiting for an answer still gets one.
    events = _drive(Parts(b"data: " + deep + b"\n\n"))
    assert b"-32000" in events[-1] and json.loads(events[-1].split(b"data: ")[1])["id"] == 1
    r = asyncio.run(_ask(_refuse(), content=deep))[1]
    assert r.status_code == 400 and r.json()["error"]["code"] == -32700
    r = asyncio.run(_ask(_refuse(), content=deep, headers={"x": "y"}))[1]
    assert r.status_code == 400


def test_an_event_may_end_in_any_line_end() -> None:
    done = b'data: {"jsonrpc":"2.0","id":1,"result":{}}'
    for end in (b"\n\n", b"\r\n\r\n", b"\r\r", b"\n\r\n", b"\r\n\n", b"\r\n\r"):
        events = _drive(Parts(done + end))
        assert events == [done + end], end
    # Split anywhere, a CR LF stays whole.
    whole = done + b"\r\n\r\n"
    for cut in range(1, len(whole)):
        events = _drive(Parts(whole[:cut], whole[cut:]))
        assert events == [whole], cut
    # One CR LF is not an end.
    events = _drive(Parts(b"data: a\r\n", b"data: b\r\n\r\n", done + b"\n\n"))
    assert events == [b"data: a\r\ndata: b\r\n\r\n", done + b"\n\n"]


@pytest.mark.usefixtures("relay")
def test_after_a_refused_initialize_calls_are_answered_without_cinna() -> None:
    asked, r = asyncio.run(_ask(_refuse(502, "Down.", "unreachable"), json=_rpc("initialize")))
    session = r.headers["mcp-session-id"]
    assert session.startswith("cinna-empty-") and len(asked) == 1
    held = {"mcp-session-id": session}
    asked, r = asyncio.run(_ask(_never, json=_rpc("tools/call"), headers=held))
    assert r.json()["result"]["content"][0]["text"] == "Down."
    asked, r = asyncio.run(_ask(_never, json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=held))
    assert r.status_code == 202
    assert asyncio.run(_ask(_never, "DELETE", headers=held))[1].status_code == 200
    # The next initialize, or another process without that session, is Cinna's.

    def ok(request: httpx.Request) -> httpx.Response:
        assert "mcp-session-id" not in request.headers
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}},
                              headers={"mcp-session-id": "real"})

    asked, r = asyncio.run(_ask(ok, json=_rpc("initialize"), headers=held))
    assert len(asked) == 1 and r.headers["mcp-session-id"] == "real"
    asked, r = asyncio.run(_ask(ok, json=_rpc("tools/list")))
    assert len(asked) == 1


@pytest.mark.usefixtures("relay")
def test_only_a_version_that_is_a_string_is_echoed() -> None:
    def version(value: Any) -> Any:
        asked = _rpc("initialize")
        asked["params"] = {"protocolVersion": value}
        r = asyncio.run(_ask(_refuse(), json=asked))[1]
        return r.json()["result"]["protocolVersion"]

    assert version("2025-03-26") == "2025-03-26"
    for odd in ({"x": 1}, ["a"], 5, "", "v" * 1000, None):
        assert version(odd) == "2025-06-18"


def test_plugins_are_staged_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    import inspect
    import threading

    adapter = _adapter()
    adapter._restart_wanted = False
    adapter._turns_under_way = 0
    adapter._resolve_mode = lambda mode: None  # type: ignore[method-assign]
    adapter._turn_metadata = lambda started_at: {}  # type: ignore[method-assign]
    adapter._error_metadata = lambda run, started_at: {}  # type: ignore[method-assign]
    threads: list[str] = []

    async def ensure() -> bool:
        return False

    async def written(prompt: str) -> None:
        raise RuntimeError("stop here")

    class Prompts:
        def generate_prompt(self, mode: str, session_state: Any = None) -> str:
            threads.append(threading.current_thread().name)
            return "p"

    adapter._ensure_process = ensure  # type: ignore[method-assign]
    adapter._write_agents_md = written  # type: ignore[method-assign]
    adapter.prompt_generator = Prompts()

    async def turn() -> None:
        async for _ in adapter._stream_turn(
            "x", None, None, None, "conversation", None, False, None, 0.0
        ):
            pass

    asyncio.run(turn())
    assert threads and threads[0] != threading.main_thread().name

    from core.server.adapters.opencode_sdk_adapter import OpenCodeAdapter

    assert "to_thread(self._prepare_runtime_dir)" in inspect.getsource(OpenCodeAdapter._spawn)
    source = inspect.getsource(ClaudeCodeAdapter._stream_turn)
    assert "to_thread(\n                        self.agent_env_service.get_active_plugins_for_mode" in source
    assert "to_thread(\n                            self.prompt_generator.generate_prompt" in source


@pytest.mark.usefixtures("relay")
def test_a_withheld_soft_restart_is_asked_for_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(plugin_mcp.time, "monotonic", lambda: now[0])
    init = _rpc("initialize")
    refusal = _refuse(502, code="unreachable")
    asyncio.run(_ask(refusal, json=init))
    assert plugin_mcp.take_answered_empty()
    asyncio.run(_ask(refusal, json=init))
    now[0] += 20
    assert not plugin_mcp.take_answered_empty()  # Too soon: withheld, not lost.
    now[0] += 5000
    assert plugin_mcp.take_answered_empty()
    assert not plugin_mcp.take_answered_empty()


def test_a_question_left_in_an_abandoned_chat_does_not_hold_a_restart() -> None:
    from types import SimpleNamespace

    from core.server.adapters import opencode_sdk_adapter as module

    adapter = _adapter()
    adapter._turns_under_way = 1
    parked = SimpleNamespace(
        streaming=False, pending_question=("r", []), question_at=time.monotonic()
    )
    adapter._runs = {"s": parked}
    asyncio.run(adapter._restart_if_wanted())
    assert not adapter.stopped
    parked.question_at -= module.ABANDONED_QUESTION_SECONDS + 1
    asyncio.run(adapter._restart_if_wanted())
    assert adapter.stopped == [1]
    assert parked.pending_question is not None  # The question itself stays.


def test_a_sign_in_while_the_engine_starts_is_kept() -> None:
    adapter = _adapter()
    seen: list[bool] = []

    def prepare() -> None:
        seen.append(adapter._restart_wanted)
        adapter.restart_when_idle()  # The owner signs in while it starts.

    def no_env() -> dict:
        raise RuntimeError("stop here")

    adapter._prepare_runtime_dir = prepare  # type: ignore[method-assign]
    adapter._process_env = no_env  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        asyncio.run(adapter._spawn())
    assert seen == [False] and adapter._restart_wanted


def test_the_servers_are_not_published_before_they_are_complete(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(plugin_mcp, "STATE_FILE", tmp_path / "state.json")
    link = "12345678-1234-5678-1234-567812345678"
    entry = {
        "marketplace_name": "m",
        "plugin_name": "p",
        "mcp": {"acme": {"mode": "hidden", "link_id": link}},
    }
    monkeypatch.setattr(plugin_mcp, "_servers", {"old": {}})
    seen: list[Any] = []
    real = plugin_mcp._valid_servers

    def watch(value: Any) -> Any:
        seen.append(plugin_mcp._servers)
        return real(value)

    monkeypatch.setattr(plugin_mcp, "_valid_servers", watch)
    plugin_mcp.store([entry])
    assert seen == [{"old": {}}]
    assert plugin_mcp.servers_of("m", "p") == {"acme": {"mode": "hidden", "link_id": link}}

    seen.clear()
    monkeypatch.setattr(plugin_mcp, "_servers", None)
    plugin_mcp._load()
    assert seen == [None]


def test_staging_is_not_overwritten_by_a_read_that_started_before_it(
    run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    import json
    from types import SimpleNamespace

    run_dir.mkdir(parents=True)
    plugin_mcp.STATE_FILE.write_text("{}")
    reading = threading.Event()
    go = threading.Event()

    def slow_loads(text: str) -> object:
        loaded = json.loads(text)
        reading.set()
        go.wait(2)
        return loaded

    monkeypatch.setattr(
        plugin_mcp, "json", SimpleNamespace(loads=slow_loads, dumps=json.dumps)
    )
    loader = threading.Thread(target=plugin_mcp._load)
    loader.start()
    assert reading.wait(2)
    storer = threading.Thread(
        target=lambda: plugin_mcp.store(
            [{"marketplace_name": "market", "plugin_name": "demo", "mcp": {"acme": PROXY}}]
        )
    )
    storer.start()
    go.set()
    loader.join(5)
    storer.join(5)
    assert plugin_mcp._servers == {"market/demo": {"acme": PROXY}}
