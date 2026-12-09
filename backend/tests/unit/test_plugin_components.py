"""Plugin tree analyser — what a checked-out plugin contains. Pure, no DB.

The API-observable path (components on sync / entries / discover rows) is
covered in ``tests/api/agents/marketplace_skills/marketplace_plugin_snapshots_test.py``.
"""
import json
from pathlib import Path

import pytest

from app.services.agents.skill_manifest import DEFAULT_MAX_TOTAL_BYTES
from app.services.plugins.plugin_components import (
    analyse_plugin_tree,
    effective_claude_version,
)


def _put(root: Path, files: dict) -> Path:
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            content if isinstance(content, str) else json.dumps(content), encoding="utf-8"
        )
    return root


def _skill_md(name: str) -> str:
    return f"---\nname: {name}\ndescription: Does {name}.\n---\n\n# {name}\n"


def _mcp(servers: dict) -> dict:
    return {".mcp.json": {"mcpServers": servers}}


def _server(analysis, name: str) -> dict:
    return next(s for s in analysis.components["mcp_servers"] if s["name"] == name)


def test_manifest_default_folders_skills_commands_agents_and_hooks(tmp_path: Path) -> None:
    """Default folders + manifest-declared dirs; nested commands as sub:stem; hook events sorted."""
    _put(
        tmp_path,
        {
            ".claude-plugin/plugin.json": {"name": "p", "skills": "./extra-skills"},
            "skills/alpha/SKILL.md": _skill_md("alpha"),
            "extra-skills/beta/SKILL.md": _skill_md("beta"),
            "commands/deploy.md": "# deploy",
            "commands/git/commit.md": "# commit",
            "agents/reviewer.md": "# reviewer",
            "hooks/hooks.json": {"hooks": {"Stop": [], "PreToolUse": []}},
        },
    )
    a = analyse_plugin_tree(tmp_path, {"name": "p"}, "claude")
    assert a.reason is None
    assert sorted(s["name"] for s in a.components["skills"]) == ["alpha", "beta"]
    assert a.components["commands"] == ["deploy", "git:commit"]
    assert a.components["agents"] == ["reviewer"]
    assert a.components["hooks"] == {"events": ["PreToolUse", "Stop"]}
    assert a.runs_code is True
    assert a.total_bytes > 0
    assert [rel for rel, _ in a.files] == sorted(rel for rel, _ in a.files)


def test_mcp_transport_and_runtime_matrix(tmp_path: Path) -> None:
    """stdio per command basename, explicit type wins, streamable-http -> http."""
    _put(
        tmp_path,
        _mcp(
            {
                "n": {"command": "npx", "args": ["-y", "pkg"]},
                "u": {"command": "uvx", "args": ["pkg"]},
                "d": {"command": "docker", "args": ["run", "img"]},
                "o": {"command": "/usr/local/bin/mytool"},
                "h": {"url": "https://x.test/mcp"},
                "s": {"type": "sse", "url": "https://x.test/sse"},
                "sh": {"type": "streamable-http", "url": "https://x.test/s"},
            }
        ),
    )
    a = analyse_plugin_tree(tmp_path, {"name": "p"}, "claude")
    got = {s["name"]: (s["transport"], s["runtime"]) for s in a.components["mcp_servers"]}
    assert got == {
        "n": ("stdio", "node"),
        "u": ("stdio", "python"),
        "d": ("stdio", "docker"),
        "o": ("stdio", None),
        "h": ("http", None),
        "s": ("sse", None),
        "sh": ("http", None),
    }


def test_flat_mcp_json_without_wrapper_key(tmp_path: Path) -> None:
    _put(tmp_path, {".mcp.json": {"solo": {"command": "node", "args": ["x.js"]}}})
    a = analyse_plugin_tree(tmp_path, {"name": "p"}, "claude")
    assert [s["name"] for s in a.components["mcp_servers"]] == ["solo"]


def test_env_placeholders_secrets_and_engine_variables(tmp_path: Path) -> None:
    """${VAR} and KEY/TOKEN names are secret; a value that is only ${CLAUDE_PLUGIN_*} is skipped."""
    _put(
        tmp_path,
        _mcp(
            {
                "srv": {
                    "command": "npx",
                    "args": ["${CLAUDE_PLUGIN_ROOT}/bin"],
                    "env": {
                        "API_KEY": "${MY_API_KEY}",
                        "REGION": "us-east-1",
                        "DB_PASSWORD": "literal",
                        "CFG": "${CLAUDE_PLUGIN_ROOT}/cfg.json",
                        "CLAUDE_PLUGIN_DATA": "x",
                    },
                },
                "remote": {
                    "url": "https://x.test/mcp",
                    "headers": {"Authorization": "Bearer ${REMOTE_TOKEN}"},
                },
            }
        ),
    )
    a = analyse_plugin_tree(tmp_path, {"name": "p"}, "claude")
    env = {e["name"]: e["secret"] for e in _server(a, "srv")["env"]}
    assert env["API_KEY"] is True
    assert env["REGION"] is False
    assert env["DB_PASSWORD"] is True
    assert "CFG" not in env and "CLAUDE_PLUGIN_DATA" not in env
    assert not any(n.startswith("CLAUDE_PLUGIN_") for n in env)
    assert _server(a, "srv")["auth"] == "env"
    remote = _server(a, "remote")
    assert remote["auth"] == "bearer"
    assert {"name": "REMOTE_TOKEN", "secret": True} in remote["env"]


def test_oauth_http_server_and_open_http_server_auth(tmp_path: Path) -> None:
    _put(
        tmp_path,
        _mcp(
            {
                "oa": {"type": "http", "url": "https://x.test", "oauth": {"clientId": "c"}},
                "open": {"type": "http", "url": "https://y.test"},
                "bare": {"command": "uvx", "args": ["p"]},
            }
        ),
    )
    a = analyse_plugin_tree(tmp_path, {"name": "p"}, "claude")
    assert _server(a, "oa")["auth"] == "oauth"
    assert _server(a, "open")["auth"] == "none"
    assert _server(a, "bare")["auth"] == "none"


def test_inline_strict_false_entry_components_are_merged(tmp_path: Path) -> None:
    """A strict:false catalog entry declares components the tree has no manifest for."""
    _put(tmp_path, {"cmds/hello.md": "# hello", "README.md": "x"})
    entry = {
        "name": "inline",
        "strict": False,
        "commands": ["./cmds/"],
        "mcpServers": {"s": {"type": "http", "url": "https://x.test"}},
        "lspServers": {"go": {"command": "gopls"}},
        "hooks": {"PostToolUse": []},
    }
    a = analyse_plugin_tree(tmp_path, entry, "claude")
    assert a.reason is None
    assert a.components["commands"] == ["hello"]
    assert [s["name"] for s in a.components["mcp_servers"]] == ["s"]
    assert a.components["lsp_servers"] == ["go"]
    assert a.components["hooks"] == {"events": ["PostToolUse"]}


def test_root_skill_md_is_one_skill_unless_skills_folder_exists(tmp_path: Path) -> None:
    _put(tmp_path, {"SKILL.md": _skill_md("rooty")})
    a = analyse_plugin_tree(tmp_path, {"name": "rooty"}, "claude")
    assert [s["name"] for s in a.components["skills"]] == ["rooty"]
    assert a.reason is None

    other = tmp_path / "other"
    _put(other, {"SKILL.md": _skill_md("rooty"), "skills/inner/SKILL.md": _skill_md("inner")})
    b = analyse_plugin_tree(other, {"name": "rooty"}, "claude")
    assert [s["name"] for s in b.components["skills"]] == ["inner"]


def test_lsp_servers_from_lsp_json(tmp_path: Path) -> None:
    _put(tmp_path, {".lsp.json": {"py": {"command": "pyright"}, "ts": {"command": "tsserver"}}})
    a = analyse_plugin_tree(tmp_path, {"name": "p"}, "claude")
    assert a.components["lsp_servers"] == ["py", "ts"]
    assert a.runs_code is True


def test_codex_manifest_is_read_for_codex_format(tmp_path: Path) -> None:
    _put(
        tmp_path,
        {".codex-plugin/plugin.json": {"name": "c", "skills": "./sk"}, "sk/one/SKILL.md": _skill_md("one")},
    )
    a = analyse_plugin_tree(tmp_path, {"name": "c"}, "codex")
    assert [s["name"] for s in a.components["skills"]] == ["one"]


def test_tree_without_components_reports_no_components(tmp_path: Path) -> None:
    _put(tmp_path, {"README.md": "hi", "src/main.py": "print(1)"})
    a = analyse_plugin_tree(tmp_path, {"name": "p"}, "claude")
    assert a.reason == "no_components"
    assert a.runs_code is False
    assert a.components["skills"] == [] and a.components["hooks"] is None


def test_symlink_anywhere_is_unsafe_path(tmp_path: Path) -> None:
    _put(tmp_path, {"skills/a/SKILL.md": _skill_md("a")})
    (tmp_path / "skills" / "a" / "link").symlink_to("/etc/passwd")
    a = analyse_plugin_tree(tmp_path, {"name": "p"}, "claude")
    assert a.reason == "unsafe_path"
    assert a.files == []

    d = tmp_path / "dirlink"
    d.parent.mkdir(exist_ok=True)
    clean = tmp_path.parent / (tmp_path.name + "_dirlink")
    _put(clean, {"commands/x.md": "x"})
    (clean / "ln").symlink_to(clean / "commands")
    assert analyse_plugin_tree(clean, {"name": "p"}, "claude").reason == "unsafe_path"


def test_declared_path_escaping_the_root_is_unsafe_path(tmp_path: Path) -> None:
    _put(tmp_path, {".claude-plugin/plugin.json": {"commands": "../outside"}})
    a = analyse_plugin_tree(tmp_path, {"name": "p"}, "claude")
    assert a.reason == "unsafe_path"


def test_tree_over_the_cap_is_too_large(tmp_path: Path) -> None:
    _put(tmp_path, {"commands/x.md": "x"})
    with open(tmp_path / "big.bin", "wb") as fh:
        fh.truncate(DEFAULT_MAX_TOTAL_BYTES + 1)
    a = analyse_plugin_tree(tmp_path, {"name": "p"}, "claude")
    assert a.reason == "too_large"


@pytest.mark.parametrize(
    "files,expected",
    [
        ({"skills/a/SKILL.md": _skill_md("a")}, False),
        ({"skills/a/SKILL.md": _skill_md("a"), "skills/a/scripts/run.sh": "echo"}, True),
        ({"commands/c.md": "c"}, False),
        ({"agents/a.md": "a"}, False),
        (_mcp({"h": {"type": "http", "url": "https://x.test"}}), False),
        (_mcp({"s": {"command": "npx"}}), True),
        ({"hooks/hooks.json": {"hooks": {"Stop": []}}}, True),
        ({".lsp.json": {"x": {"command": "x"}}}, True),
    ],
    ids=[
        "skill-no-scripts", "skill-scripts", "commands", "agents",
        "http-mcp", "stdio-mcp", "hooks", "lsp",
    ],
)
def test_runs_code_truth_table(tmp_path: Path, files: dict, expected: bool) -> None:
    _put(tmp_path, files)
    a = analyse_plugin_tree(tmp_path, {"name": "p"}, "claude")
    assert a.reason is None
    assert a.runs_code is expected


_PLAIN_FM = "---\ndescription: d\n---\n"


@pytest.mark.parametrize(
    "files,expected",
    [
        ({"commands/s.md": "Status:\n!`git status`\n"}, True),
        ({"commands/s.md": "Run this first:\n!git log -5\n"}, True),
        ({"commands/s.md": "---\nallowed-tools: Bash(git:*)\n---\nCommit.\n"}, True),
        ({"commands/s.md": "---\nallowed-tools: [Read, \"Bash(npm test)\"]\n---\nx\n"}, True),
        ({"agents/a.md": "---\nname: a\ntools: Read, Grep, Bash\n---\nYou review.\n"}, True),
        ({"commands/nested/s.md": "!`ls`"}, True),
        ({"commands/s.md": _PLAIN_FM + "Summarise ![diagram](d.png) the diff.\n"}, False),
        ({"commands/s.md": "---\nallowed-tools: Read, Grep\n---\nWow! Great.\n"}, False),
        ({"agents/a.md": "---\nname: a\ntools: Read\n---\nYou review.\n"}, False),
    ],
    ids=[
        "inline-bang", "line-bang", "allowed-tools-bash", "allowed-tools-list-bash",
        "agent-tools-bash", "nested-command", "plain-command-image",
        "allowed-tools-no-bash", "agent-no-bash",
    ],
)
def test_runs_code_commands_and_agents_running_shell(
    tmp_path: Path, files: dict, expected: bool
) -> None:
    """A command / agent that runs shell makes runs_code true; components unchanged."""
    _put(tmp_path, files)
    a = analyse_plugin_tree(tmp_path, {"name": "p"}, "claude")
    assert a.reason is None
    assert a.runs_code is expected


def test_runs_code_from_declared_command_path(tmp_path: Path) -> None:
    _put(
        tmp_path,
        {
            ".claude-plugin/plugin.json": {"name": "p", "commands": "./cmds"},
            "cmds/go.md": "!`make`",
        },
    )
    a = analyse_plugin_tree(tmp_path, {"name": "p"}, "claude")
    assert a.components["commands"] == ["go"]
    assert a.runs_code is True


def _archive(tmp_path: Path, files: dict) -> Path:
    from app.services.skills.skill_archive import build_tree_archive

    tree = _put(tmp_path / "tree", files)
    members = sorted(
        (p.relative_to(tree).as_posix(), p) for p in tree.rglob("*") if p.is_file()
    )
    out = tmp_path / "a.tar.gz"
    out.write_bytes(build_tree_archive("p", members))
    return out


def test_backfill_reanalyses_the_stored_archive(tmp_path: Path) -> None:
    from app.services.plugins.plugin_runs_code_backfill import runs_code_from_archive

    shell = _archive(tmp_path / "s", {"commands/s.md": "!`git status`"})
    plain = _archive(tmp_path / "p", {"commands/s.md": "Summarise."})
    assert runs_code_from_archive(shell, "p", None, "claude") is True
    assert runs_code_from_archive(plain, "p", {"strict": True}, "claude") is False
    assert runs_code_from_archive(tmp_path / "missing.tar.gz", "p", None, "claude") is None
    # An archive whose tree no longer analyses (wrong prefix) is left alone.
    assert runs_code_from_archive(shell, "other", None, "claude") is None


def test_skill_components_report_has_dashboards(tmp_path: Path) -> None:
    """Each skill component carries ``has_dashboards`` next to ``has_scripts``."""
    _put(
        tmp_path,
        {
            "skills/with-dash/SKILL.md": _skill_md("with-dash"),
            "skills/with-dash/dashboards/main/component.json": {},
            "skills/plain/SKILL.md": _skill_md("plain"),
        },
    )
    a = analyse_plugin_tree(tmp_path, {"name": "p"}, "claude")
    by_name = {s["name"]: s for s in a.components["skills"]}
    assert by_name["with-dash"]["has_dashboards"] is True
    assert by_name["plain"]["has_dashboards"] is False


_MANIFEST = ".claude-plugin/plugin.json"


@pytest.mark.parametrize(
    ("manifest", "expected"),
    [
        ({"version": "2.3.4"}, "2.3.4"),
        ({"version": "  1.0.0\n"}, "1.0.0"),
        ({"version": "v" * 100}, "v" * 100),
        ({"version": "v" * 101}, None),
        ({"version": "1.0\u00000"}, None),
        ({"version": "1.0\n2.0"}, None),
        ({"version": "   "}, None),
        ({"version": 2}, None),
        ({"version": ["1.0"]}, None),
        ({"name": "p"}, None),
        (["1.0"], None),
        ("{not json", None),
        ("[" * 100_000, None),
        (None, None),
    ],
    ids=[
        "plain", "stripped", "100-chars", "101-chars", "nul", "newline", "blank",
        "number", "list", "no-version", "not-an-object", "invalid-json",
        "deeply-nested", "no-manifest",
    ],
)
def test_claude_manifest_version(tmp_path: Path, manifest, expected) -> None:
    """The key is always present for claude; an unusable value is None, never an error."""
    files: dict = {"commands/go.md": "# go"}
    if manifest is not None:
        files[_MANIFEST] = manifest
    a = analyse_plugin_tree(_put(tmp_path, files), {"name": "p"}, "claude")
    assert a.reason is None
    assert a.components["manifest_version"] == expected


def test_manifest_version_is_claude_only(tmp_path: Path) -> None:
    _put(
        tmp_path,
        {
            _MANIFEST: {"version": "1.0"},
            ".codex-plugin/plugin.json": {"version": "2.0"},
            "skills/alpha/SKILL.md": _skill_md("alpha"),
        },
    )
    a = analyse_plugin_tree(tmp_path, {"name": "p"}, "codex")
    assert a.reason is None
    assert "manifest_version" not in a.components


@pytest.mark.parametrize(
    ("entry_version", "components", "expected"),
    [
        ("1.0", {"manifest_version": "2.0"}, "1.0"),
        ("", {"manifest_version": "2.0"}, "2.0"),
        (None, {"manifest_version": "2.0"}, "2.0"),
        (None, {"manifest_version": None}, ""),
        (3, {"manifest_version": "2.0"}, "2.0"),
        (3, None, ""),
        ("", {}, ""),
        (None, None, ""),
    ],
)
def test_effective_claude_version(entry_version, components, expected) -> None:
    assert effective_claude_version(entry_version, components) == expected


# ── api_token slot ``auth`` / ``fields`` (api-credential-fields V5, V10) ──────

_CINNA = ".cinna-plugin/plugin.json"


def _cinna_slots(tmp_path: Path, credentials, **extra):
    manifest = {"schema": 1, "credentials": credentials, **extra}
    _put(tmp_path, {_CINNA: manifest})
    analysis = analyse_plugin_tree(tmp_path, {"name": "p"}, "claude")
    return analysis.components["credentials"], analysis.components["warnings"]


def _token_slot(**extra) -> dict:
    return {"slot": "api.example.com", "type": "api_token", **extra}


def test_plugin_json_auth_and_fields_are_parsed_and_defaulted(tmp_path: Path) -> None:
    slots, warnings = _cinna_slots(
        tmp_path,
        [
            _token_slot(
                auth={"scheme": "basic", "username": "{param.email}"},
                fields=[
                    {"key": "email", "label": "Email", "placeholder": "me@org.com"},
                    {"key": "region", "required": False, "default": "eu", "description": "Region"},
                    {"key": "acct", "secret": True},
                ],
            )
        ],
    )
    assert warnings == []
    assert slots[0]["auth"] == {"scheme": "basic", "username": "{param.email}"}
    assert slots[0]["fields"] == [
        {"key": "email", "label": "Email", "placeholder": "me@org.com",
         "required": True, "secret": False},
        {"key": "region", "description": "Region", "required": False,
         "secret": False, "default": "eu"},
        {"key": "acct", "required": True, "secret": True},
    ]


def test_plugin_json_query_and_custom_auth(tmp_path: Path) -> None:
    slots, warnings = _cinna_slots(
        tmp_path,
        [
            _token_slot(slot="q.example.com", auth={"scheme": "query", "query_param": "api_key"}),
            _token_slot(
                slot="c.example.com",
                auth={"scheme": "custom", "template": "X-Acct: {param.acct}"},
                fields=[{"key": "acct"}],
            ),
        ],
    )
    assert warnings == []
    assert slots[0]["auth"] == {"scheme": "query", "query_param": "api_key"}
    assert "fields" not in slots[0]
    assert slots[1]["auth"] == {"scheme": "custom", "template": "X-Acct: {param.acct}"}


def test_manifest_without_new_keys_yields_identical_slots(tmp_path: Path) -> None:
    slots, warnings = _cinna_slots(
        tmp_path, [_token_slot(description="GitHub token"), {"slot": "o", "type": "oauth2_app"}]
    )
    assert warnings == []
    assert slots == [
        {"slot": "api.example.com", "type": "api_token",
         "description": "GitHub token", "source": "plugin"},
        {"slot": "o", "type": "oauth2_app", "description": None, "source": "plugin"},
    ]


@pytest.mark.parametrize(
    "slot",
    [
        _token_slot(auth={"scheme": "oauth"}),
        _token_slot(auth={"scheme": "basic"}),
        _token_slot(auth={"scheme": "query"}),
        _token_slot(auth={"scheme": "query", "query_param": "bad name"}),
        _token_slot(auth="bearer"),
        _token_slot(auth={"scheme": "basic", "username": "{param.nope}"}),
        _token_slot(fields="email"),
        _token_slot(fields=[{"key": "Bad-Key"}]),
        _token_slot(fields=[{"key": "a"}, {"key": "a"}]),
        _token_slot(fields=[{"key": "a", "secret": True, "default": "x"}]),
        _token_slot(fields=[{"key": "a", "required": "yes"}]),
        _token_slot(fields=[{"key": f"k{i}"} for i in range(21)]),
        _token_slot(fields=[{"label": "no key"}]),
    ],
    ids=[
        "unknown-scheme", "basic-no-username", "query-no-param", "query-bad-name",
        "auth-not-object", "undeclared-placeholder", "fields-not-list", "bad-key",
        "duplicate-key", "secret-default", "bad-flag", "too-many-fields", "no-key",
    ],
)
def test_invalid_auth_or_fields_is_cinna_manifest_invalid_and_declares_nothing(
    tmp_path: Path, slot: dict
) -> None:
    slots, warnings = _cinna_slots(tmp_path, [slot, {"slot": "ok", "type": "oauth2_app"}])
    assert slots == []
    assert [w["code"] for w in warnings] == ["cinna_manifest_invalid"]


def test_auth_and_fields_are_ignored_on_other_types(tmp_path: Path) -> None:
    slots, warnings = _cinna_slots(
        tmp_path,
        [{"slot": "o", "type": "oauth2_app", "auth": {"scheme": "bogus"}, "fields": "junk"}],
    )
    assert warnings == []
    assert slots == [{"slot": "o", "type": "oauth2_app", "description": None, "source": "plugin"}]


def test_skill_md_nested_auth_and_fields_are_ignored(tmp_path: Path) -> None:
    skill = (
        "---\nname: s\ndescription: Does s.\ncredentials:\n"
        "  - slot: api.example.com\n    type: api_token\n    description: Tok\n"
        "    auth: basic\n    fields: email\n---\n\n# s\n"
    )
    _put(tmp_path, {"skills/s/SKILL.md": skill})
    a = analyse_plugin_tree(tmp_path, {"name": "p"}, "claude")
    assert a.components["warnings"] == []
    assert a.components["credentials"] == [
        {"slot": "api.example.com", "type": "api_token",
         "description": "Tok", "source": "skill:s"}
    ]


def test_merged_credential_slots_first_auth_wins_and_fields_union_by_key() -> None:
    from app.services.plugins.plugin_credential_slots import merged_credential_slots

    components = {
        "credentials": [
            {"slot": "s", "type": "api_token", "description": None, "source": "plugin",
             "fields": [{"key": "a", "required": True}]},
            {"slot": "s", "type": "api_token", "description": "D", "source": "skill:x",
             "auth": {"scheme": "query", "query_param": "k"},
             "fields": [{"key": "a", "required": False}, {"key": "b", "required": True}]},
            {"slot": "s", "type": "api_token", "description": None, "source": "skill:y",
             "auth": {"scheme": "bearer"}},
            {"slot": "plain", "type": "api_token", "description": None, "source": "plugin"},
        ]
    }
    merged = merged_credential_slots(components)
    assert len(merged) == 2
    s = merged[0]
    assert s["source"] == "plugin" and s["description"] == "D"
    # a later auth fills the missing one; the next later one does not replace it
    assert s["auth"] == {"scheme": "query", "query_param": "k"}
    assert s["fields"] == [{"key": "a", "required": True}, {"key": "b", "required": True}]
    # undeclared slot: keys omitted
    assert merged[1] == {"slot": "plain", "type": "api_token", "description": None, "source": "plugin"}
