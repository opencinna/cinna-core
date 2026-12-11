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


# ── repositories[] and mcp[] needs (plugin-requirements T1, plan §1.1 / §2.3) ──
#
# Plan: docs/plans/plugin-requirements.md. Pure analyser tests; the served
# shapes are covered in tests/api/addons/addons_directory_test.py and the
# re-analysis of old rows in
# tests/api/agents/marketplace_skills/marketplace_plugin_credentials_test.py.

_WHERE = "in .cinna-plugin/plugin.json"
_REPO_URL = "https://github.com/acme/product-specs"


def _R(n: int, problem: str) -> str:
    return f"The repository entry {n} {_WHERE} was ignored: {problem}"


def _M(n: int, problem: str) -> str:
    return f"The MCP entry {n} {_WHERE} was ignored: {problem}"


def _analyse_needs(tmp_path: Path, manifest: dict, files: dict | None = None, entry=None):
    _put(tmp_path, {_CINNA: {"schema": 1, **manifest}, **(files or {})})
    return analyse_plugin_tree(tmp_path, entry or {"name": "p"}, "claude")


def _repos(tmp_path: Path, raw) -> tuple[list[dict], list[str]]:
    a = _analyse_needs(tmp_path, {"repositories": raw})
    warnings = a.components["warnings"]
    assert {w["code"] for w in warnings} <= {"cinna_repository_invalid"}
    assert a.components["mcp"] == []
    return a.components["repositories"], [w["message"] for w in warnings]


def _entry(**kw) -> dict:
    return {"role": "specs", "url": _REPO_URL, **kw}


def _kept(**kw) -> dict:
    return {
        "role": "specs", "url": _REPO_URL, "owner": None, "access": "read",
        "description": None, **kw,
    }


_REPO_SHAPE = "the url must look like https://<host>/<owner>/<repo>"
_ROLE_MSG = (
    "it needs a role of lower case letters, digits, '_' or '-', "
    "starting with a letter, at most 40 characters"
)

_REPO_CASES = [
    ("not-a-list-string", "x", [],
     [f"The repositories {_WHERE} were ignored: it must be a list of entries, each with a role and a url"]),
    ("not-a-list-null", "NULL", [],
     [f"The repositories {_WHERE} were ignored: it must be a list of entries, each with a role and a url"]),
    ("entry-not-object", ["x", 5], [],
     [_R(1, "it must be an object with a role and a url"), _R(2, "it must be an object with a role and a url")]),
    ("role-absent", [{"url": None}], [], [_R(1, _ROLE_MSG)]),
    ("role-not-text", [_entry(role=5)], [], [_R(1, _ROLE_MSG)]),
    ("role-uppercase", [_entry(role="Specs")], [], [_R(1, _ROLE_MSG)]),
    ("role-padded", [_entry(role=" specs")], [], [_R(1, _ROLE_MSG)]),
    ("role-digit-first", [_entry(role="1specs")], [], [_R(1, _ROLE_MSG)]),
    ("role-41-chars", [_entry(role="a" * 41)], [], [_R(1, _ROLE_MSG)]),
    ("role-40-chars-ok", [_entry(role="a" * 40)], [_kept(role="a" * 40)], []),
    ("role-with-dash-underscore", [_entry(role="a-b_c9")], [_kept(role="a-b_c9")], []),
    ("role-duplicate", [_entry(), _entry(url=None)], [_kept()],
     [_R(2, "the role 'specs' is declared twice")]),
    ("url-key-absent", [{"role": "specs"}], [],
     [_R(1, "it needs a url (null when the user chooses the repository)")]),
    ("url-not-text", [_entry(url=5)], [], [_R(1, "the url must be text or null")]),
    ("url-null", [_entry(url=None)], [_kept(url=None)], []),
    ("url-over-300", [_entry(url="https://github.com/acme/" + "a" * 300)], [],
     [_R(1, "the url is longer than 300 characters")]),
    ("url-http", [_entry(url="http://github.com/acme/x")], [], [_R(1, "the url must start with https://")]),
    ("url-git-at", [_entry(url="git@github.com:acme/x.git")], [], [_R(1, "the url must start with https://")]),
    ("url-ssh", [_entry(url="ssh://git@github.com/acme/x")], [], [_R(1, "the url must start with https://")]),
    ("url-no-scheme", [_entry(url="github.com/acme/x")], [], [_R(1, "the url must start with https://")]),
    ("url-empty", [_entry(url="")], [], [_R(1, "the url must start with https://")]),
    ("url-userinfo", [_entry(url="https://user:pw@github.com/acme/x")], [],
     [_R(1, "the url must not contain a user name or password")]),
    ("url-token-userinfo", [_entry(url="https://tok@github.com/acme/x")], [],
     [_R(1, "the url must not contain a user name or password")]),
    ("url-port", [_entry(url="https://github.com:8443/acme/x")], [], [_R(1, _REPO_SHAPE)]),
    ("url-query", [_entry(url="https://github.com/acme/x?a=1")], [], [_R(1, _REPO_SHAPE)]),
    ("url-fragment", [_entry(url="https://github.com/acme/x#a")], [], [_R(1, _REPO_SHAPE)]),
    ("url-missing-segment", [_entry(url="https://github.com/acme")], [], [_R(1, _REPO_SHAPE)]),
    ("url-extra-segment", [_entry(url="https://github.com/acme/x/tree/main")], [], [_R(1, _REPO_SHAPE)]),
    ("url-whitespace", [_entry(url="https://github.com/acme/my repo")], [], [_R(1, _REPO_SHAPE)]),
    ("url-trailing-space", [_entry(url=_REPO_URL + " ")], [], [_R(1, _REPO_SHAPE)]),
    ("url-non-ascii", [_entry(url="https://github.com/acme/spécs")], [], [_R(1, _REPO_SHAPE)]),
    ("url-dot-segment", [_entry(url="https://github.com/./x")], [], [_R(1, _REPO_SHAPE)]),
    ("url-dotdot-segment", [_entry(url="https://github.com/acme/..")], [], [_R(1, _REPO_SHAPE)]),
    ("url-at-after-slash", [_entry(url="https://github.com/acme/x@y")], [], [_R(1, _REPO_SHAPE)]),
    ("url-normalised",
     [_entry(url="HTTPS://GitHub.COM/Acme/Product-Specs.GIT///")], [_kept(url="https://github.com/Acme/Product-Specs")], []),
    ("url-only-one-git-removed",
     [_entry(url="https://github.com/acme/x.git.git")], [_kept(url="https://github.com/acme/x.git")], []),
    ("url-trailing-slash-after-git",
     [_entry(url="https://github.com/acme/x.git/")], [_kept(url="https://github.com/acme/x")], []),
    ("two-roles-share-a-url", [_entry(role="a"), _entry(role="b")], [_kept(role="a"), _kept(role="b")], []),
    ("owner-with-null-url", [_entry(url=None, owner="Acme")], [_kept(url=None, owner="Acme")], []),
    ("owner-null-is-absent", [_entry(url=None, owner=None)], [_kept(url=None)], []),
    ("owner-not-text", [_entry(url=None, owner=5)], [], [_R(1, "the owner must be an account name")]),
    ("owner-bad-chars", [_entry(url=None, owner="a b")], [], [_R(1, "the owner must be an account name")]),
    ("owner-leading-dash", [_entry(url=None, owner="-acme")], [], [_R(1, "the owner must be an account name")]),
    ("owner-with-url-is-nulled", [_entry(owner="acme")], [_kept()],
     [f"The repository entry 1 {_WHERE} has both a url and an owner: the owner is ignored"]),
    ("bad-owner-with-url-drops-the-entry", [_entry(owner="a b")], [],
     [_R(1, "the owner must be an account name")]),
    ("access-write", [_entry(access="write")], [_kept(access="write")], []),
    ("access-null-is-read", [_entry(access=None)], [_kept()], []),
    ("access-uppercase", [_entry(access="WRITE")], [], [_R(1, "access must be read or write")]),
    ("access-other", [_entry(access="admin")], [], [_R(1, "access must be read or write")]),
    ("access-not-text", [_entry(access=5)], [], [_R(1, "access must be read or write")]),
    ("description-blank", [_entry(description="   ")], [_kept()], []),
    ("description-null", [_entry(description=None)], [_kept()], []),
    ("description-trimmed", [_entry(description="  Specs live here \n")],
     [_kept(description="Specs live here")], []),
    ("description-not-text", [_entry(description=5)], [], [_R(1, "the description must be text")]),
    ("description-lone-surrogate", [_entry(description="a\ud800b")], [],
     [_R(1, "the description must be text")]),
    ("description-300-after-trim", [_entry(description="  " + "é" * 300 + "  ")],
     [_kept(description="é" * 300)], []),
    ("description-301", [_entry(description="d" * 301)], [],
     [_R(1, "the description is longer than 300 characters")]),
    ("first-problem-wins", [{"role": "BAD", "url": "http://x", "access": "no"}], [], [_R(1, _ROLE_MSG)]),
    ("unknown-keys-ignored", [_entry(extra="x", priority=1)], [_kept()], []),
    ("good-entry-after-a-bad-one", [5, _entry()], [_kept()],
     [_R(1, "it must be an object with a role and a url")]),
]


@pytest.mark.parametrize(
    "raw,expected,messages",
    [c[1:] for c in _REPO_CASES],
    ids=[c[0] for c in _REPO_CASES],
)
def test_repository_entries_are_normalised_or_dropped_with_the_exact_warning(
    tmp_path: Path, raw, expected: list, messages: list
) -> None:
    if raw == "NULL":
        raw = None
    entries, got = _repos(tmp_path, raw)
    assert entries == expected
    assert got == messages


def test_repositories_absent_or_empty_declare_nothing_silently(tmp_path: Path) -> None:
    a = _analyse_needs(tmp_path, {})
    assert a.components["repositories"] == [] and a.components["mcp"] == []
    assert a.components["warnings"] == []
    assert _repos(tmp_path / "e", []) == ([], [])


def test_more_than_ten_repositories_reads_the_first_ten_and_warns_before_entry_warnings(
    tmp_path: Path,
) -> None:
    raw = [_entry(role=f"r{i}") for i in range(12)]
    raw[1] = 5  # position 2 is bad; position 11 and 12 are never read
    raw[10] = 7
    entries, messages = _repos(tmp_path, raw)
    assert [e["role"] for e in entries] == [f"r{i}" for i in range(10) if i != 1]
    assert messages == [
        f"Only the first 10 repositories {_WHERE} are used",
        _R(2, "it must be an object with a role and a url"),
    ]


def test_repository_manifest_order_is_kept(tmp_path: Path) -> None:
    entries, _ = _repos(tmp_path, [_entry(role="zeta"), _entry(role="alpha", url=None)])
    assert [e["role"] for e in entries] == ["zeta", "alpha"]


# ── mcp[] ─────────────────────────────────────────────────────────────

_MCP_SERVERS = _mcp({"atlassian": {"type": "http", "url": "https://mcp.example.com/v1/mcp"}})


def _needs_mcp(tmp_path: Path, raw, files=None, entry=None) -> tuple[list[dict], list[str]]:
    a = _analyse_needs(tmp_path, {"mcp": raw}, files if files is not None else _MCP_SERVERS, entry)
    warnings = a.components["warnings"]
    assert {w["code"] for w in warnings} <= {"cinna_mcp_invalid"}
    assert a.components["repositories"] == []
    return a.components["mcp"], [w["message"] for w in warnings]


def _mcp_need(**kw) -> dict:
    return {"server": "atlassian", **kw}


def _mcp_kept(**kw) -> dict:
    return {
        "server": "atlassian", "description": None, "transport": "http",
        "url": "https://mcp.example.com/v1/mcp", "auth": "none", "headers": False, **kw,
    }


_MCP_CASES = [
    ("not-a-list", "x", [],
     [f"The MCP servers {_WHERE} were ignored: it must be a list of entries, each with a server"]),
    ("null", None, [],
     [f"The MCP servers {_WHERE} were ignored: it must be a list of entries, each with a server"]),
    ("entry-not-object", ["x"], [], [_M(1, "it must be an object with a server")]),
    ("server-absent", [{}], [], [_M(1, "it needs a server name")]),
    ("server-blank", [_mcp_need(server="  ")], [], [_M(1, "it needs a server name")]),
    ("server-not-text", [_mcp_need(server=5)], [], [_M(1, "it needs a server name")]),
    ("server-unknown", [_mcp_need(server="nope")], [],
     [_M(1, "the plugin defines no MCP server named 'nope'")]),
    ("server-case-sensitive", [_mcp_need(server="Atlassian")], [],
     [_M(1, "the plugin defines no MCP server named 'Atlassian'")]),
    ("server-name-cut-at-64", [_mcp_need(server="x" * 100)], [],
     [_M(1, "the plugin defines no MCP server named '" + "x" * 64 + "…'")]),
    ("server-repeated", [_mcp_need(), _mcp_need(description="again")], [_mcp_kept()],
     [_M(2, "the server 'atlassian' is listed twice")]),
    ("valid", [_mcp_need(description="  Jira and Confluence ")],
     [_mcp_kept(description="Jira and Confluence")], []),
    ("description-blank", [_mcp_need(description=" ")], [_mcp_kept()], []),
    ("description-null", [_mcp_need(description=None)], [_mcp_kept()], []),
    ("description-not-text", [_mcp_need(description=5)], [], [_M(1, "the description must be text")]),
    ("description-301", [_mcp_need(description="d" * 301)], [],
     [_M(1, "the description is longer than 300 characters")]),
    ("description-300", [_mcp_need(description="d" * 300)], [_mcp_kept(description="d" * 300)], []),
    ("good-after-bad", [7, _mcp_need()], [_mcp_kept()], [_M(1, "it must be an object with a server")]),
]


@pytest.mark.parametrize(
    "raw,expected,messages",
    [c[1:] for c in _MCP_CASES],
    ids=[c[0] for c in _MCP_CASES],
)
def test_mcp_entries_are_checked_against_the_plugins_servers_with_exact_warnings(
    tmp_path: Path, raw, expected: list, messages: list
) -> None:
    entries, got = _needs_mcp(tmp_path, raw)
    assert entries == expected
    assert got == messages


def test_more_than_ten_mcp_needs_reads_the_first_ten_and_warns_before_entry_warnings(
    tmp_path: Path,
) -> None:
    servers = {f"s{i}": {"type": "http", "url": f"https://h{i}.example.com/mcp"} for i in range(12)}
    raw = [{"server": f"s{i}"} for i in range(12)]
    raw[1] = 5
    entries, messages = _needs_mcp(tmp_path, raw, _mcp(servers))
    assert [e["server"] for e in entries] == [f"s{i}" for i in range(10) if i != 1]
    assert messages == [
        f"Only the first 10 MCP servers {_WHERE} are used",
        _M(2, "it must be an object with a server"),
    ]


def test_mcp_needs_check_the_merged_server_map_from_every_source(tmp_path: Path) -> None:
    http = lambda host: {"type": "http", "url": f"https://{host}.example.com/mcp"}  # noqa: E731
    files = {
        **_mcp({"from-file": http("file")}),
        ".claude-plugin/plugin.json": {
            "mcpServers": [
                {"from-inline": http("inline")},
                "./extra/servers.json",
            ]
        },
        "extra/servers.json": {"mcpServers": {"from-path": http("path")}},
    }
    entry = {"name": "p", "mcpServers": {"from-entry": http("entry")}}
    names = ["from-file", "from-inline", "from-path", "from-entry", "nowhere"]
    a = _analyse_needs(tmp_path, {"mcp": [{"server": n} for n in names]}, files, entry)
    assert [n["server"] for n in a.components["mcp"]] == names[:4]
    assert [n["url"] for n in a.components["mcp"]] == [
        f"https://{h}.example.com/mcp" for h in ("file", "inline", "path", "entry")
    ]
    assert [w["message"] for w in a.components["warnings"]] == [
        _M(5, "the plugin defines no MCP server named 'nowhere'")
    ]
    # the same names are the ones listed as the plugin's MCP servers
    assert {s["name"] for s in a.components["mcp_servers"]} >= set(names[:4])


# §2.3: every row of the derivation table. (config, transport, url, auth)
_URL = "https://h/mcp"
_MCP_MATRIX = [
    ("stdio-literal-env", {"command": "npx", "args": ["-y", "x", "--key", "sk-lit"],
                           "env": {"API_KEY": "sk-lit"}}, "stdio", None, "env"),
    ("stdio-plugin-root", {"command": "node", "args": ["${CLAUDE_PLUGIN_ROOT}/s.js"]},
     "stdio", None, "none"),
    ("command-and-url-no-type", {"command": "x", "url": _URL}, "stdio", None, "none"),
    ("command-and-url-with-env", {"command": "x", "url": _URL, "env": {"K": "v"}},
     "stdio", None, "env"),
    ("http-typed", {"type": "http", "url": _URL}, "http", _URL, "none"),
    ("http-untyped", {"url": _URL}, "http", _URL, "none"),
    ("streamable-http", {"type": "streamable-http", "url": _URL}, "http", _URL, "none"),
    ("sse", {"type": "sse", "url": "https://h/sse"}, "sse", "https://h/sse", "none"),
    ("oauth-http", {"type": "http", "url": _URL, "oauth": {"clientId": "c"}}, "http", _URL, "oauth"),
    ("oauth-sse", {"type": "sse", "url": _URL, "oauth": True}, "sse", _URL, "oauth"),
    ("empty-oauth-is-falsy", {"type": "http", "url": _URL, "oauth": {}}, "http", _URL, "none"),
    ("bearer-header", {"type": "http", "url": _URL, "headers": {"Authorization": "Bearer ${T}"}},
     "http", _URL, "bearer"),
    ("bearer-header-default", {"type": "sse", "url": _URL, "headers": {"Authorization": "Bearer ${T:-x}"}},
     "sse", _URL, "bearer"),
    ("env-header", {"type": "http", "url": _URL, "headers": {"X-Key": "${KEY}"}},
     "http", _URL, "env"),
    ("literal-secret-header", {"type": "http", "url": _URL, "headers": {"X-Key": "sk-lit"}},
     "http", _URL, "none"),
    ("url-host-variable", {"type": "http", "url": "https://${HOST}/mcp"}, "http", None, "none"),
    ("url-default-variable", {"type": "http", "url": "${URL:-https://h/mcp}"}, "http", None, "none"),
    ("url-userinfo", {"type": "http", "url": "https://user:pw@h/mcp"}, "http", None, "none"),
    ("url-query", {"type": "http", "url": "https://h/mcp?api_key=x"}, "http", None, "none"),
    ("url-fragment", {"type": "http", "url": "https://h/mcp#x"}, "http", None, "none"),
    ("url-http-scheme", {"type": "http", "url": "http://localhost:3000/mcp"}, "http", None, "none"),
    ("url-wss", {"type": "http", "url": "wss://h/mcp"}, "http", None, "none"),
    ("url-whitespace-inside", {"type": "http", "url": "https://h/m cp"}, "http", None, "none"),
    ("url-over-2048", {"type": "http", "url": "https://h/" + "a" * 2048}, "http", None, "none"),
    ("url-not-text", {"type": "http", "url": 5}, "http", None, "none"),
    ("url-trimmed", {"type": "http", "url": "  https://h/mcp  "}, "http", _URL, "none"),
    ("no-url-no-command", {}, "http", None, "none"),
    ("unknown-type", {"type": "weird"}, "http", None, "none"),
]


@pytest.mark.parametrize(
    "config,transport,url,auth",
    [c[1:] for c in _MCP_MATRIX],
    ids=[c[0] for c in _MCP_MATRIX],
)
def test_mcp_need_transport_url_and_auth_derivation(
    tmp_path: Path, config: dict, transport: str, url, auth: str
) -> None:
    entries, messages = _needs_mcp(tmp_path, [{"server": "srv"}], _mcp({"srv": config}))
    assert messages == []
    assert entries == [
        {
            "server": "srv", "description": None, "transport": transport, "url": url,
            "auth": auth, "headers": bool(config.get("headers")),
        }
    ]


def test_literal_secrets_never_reach_the_stored_needs_or_any_warning(tmp_path: Path) -> None:
    secrets = ["sk-header-1", "sk-env-2", "sk-arg-3", "pw-userinfo-4", "sk-query-5", "sk-desc-6"]
    servers = {
        "hdr": {"type": "http", "url": _URL, "headers": {"X-Key": secrets[0]}},
        "env": {"command": "npx", "args": ["x", secrets[2]], "env": {"K": secrets[1]}},
        "usr": {"type": "http", "url": f"https://u:{secrets[3]}@h/mcp"},
        "qry": {"type": "http", "url": f"https://h/mcp?api_key={secrets[4]}"},
    }
    a = _analyse_needs(
        tmp_path,
        {
            "mcp": [{"server": s} for s in servers] + [{"server": "gone-" + secrets[5]}],
            "repositories": [
                _entry(role="a", url=f"https://tok-{secrets[5]}@github.com/acme/x"),
                _entry(role="b", description=5),
                _entry(role="c", url=f"http://github.com/{secrets[5]}/x"),
                _entry(role="d", description=secrets[5] * 100),
            ],
        },
        _mcp(servers),
    )
    served = json.dumps(a.components["mcp"])
    assert [n["server"] for n in a.components["mcp"]] == list(servers)
    messages = " ".join(w["message"] for w in a.components["warnings"])
    for secret in secrets:
        assert secret not in served
    for secret in secrets[:5]:
        assert secret not in messages
    # a url or a description is never echoed by a repository warning
    repo_messages = " ".join(
        w["message"] for w in a.components["warnings"] if w["code"] == "cinna_repository_invalid"
    )
    assert secrets[5] not in repo_messages and "github.com" not in repo_messages
    assert a.components["repositories"] == []


def test_invalid_credentials_do_not_stop_repositories_and_mcp_from_being_read(
    tmp_path: Path,
) -> None:
    a = _analyse_needs(
        tmp_path,
        {
            "credentials": "oops",
            "repositories": [_entry()],
            "mcp": [{"server": "atlassian"}],
        },
        _MCP_SERVERS,
    )
    assert a.components["credentials"] == []
    assert a.components["repositories"] == [_kept()]
    assert a.components["mcp"] == [_mcp_kept()]
    assert [w["code"] for w in a.components["warnings"]] == ["cinna_manifest_invalid"]


def test_a_bad_repositories_array_leaves_mcp_and_credentials_alone(tmp_path: Path) -> None:
    a = _analyse_needs(
        tmp_path,
        {
            "credentials": [{"slot": "api.example.com", "type": "api_token"}],
            "repositories": "no",
            "mcp": [{"server": "atlassian"}],
        },
        _MCP_SERVERS,
    )
    assert [c["slot"] for c in a.components["credentials"]] == ["api.example.com"]
    assert a.components["repositories"] == []
    assert a.components["mcp"] == [_mcp_kept()]
    assert [w["code"] for w in a.components["warnings"]] == ["cinna_repository_invalid"]


def test_warning_order_is_credentials_repositories_mcp_then_skills(tmp_path: Path) -> None:
    a = _analyse_needs(
        tmp_path,
        {"credentials": "oops", "repositories": "no", "mcp": "no"},
        {
            "skills/broken/SKILL.md": (
                "---\nname: broken\ndescription: Does broken.\ncredentials:\n"
                "  - slot: not a uri\n    type: api_token\n---\n\n# broken\n"
            )
        },
    )
    assert [w["code"] for w in a.components["warnings"]] == [
        "cinna_manifest_invalid",
        "cinna_repository_invalid",
        "cinna_mcp_invalid",
        "skill_credentials_invalid",
    ]


@pytest.mark.parametrize(
    "manifest,code",
    [
        ({"schema": 2, "repositories": [_entry()], "mcp": [{"server": "atlassian"}]},
         "cinna_manifest_schema_unsupported"),
        ({"repositories": [_entry()], "mcp": [{"server": "atlassian"}]}, "cinna_manifest_invalid"),
    ],
    ids=["schema-2", "schema-missing"],
)
def test_manifest_with_a_bad_schema_declares_no_needs(tmp_path: Path, manifest: dict, code: str) -> None:
    _put(tmp_path, {_CINNA: manifest, **_MCP_SERVERS})
    a = analyse_plugin_tree(tmp_path, {"name": "p"}, "claude")
    assert a.components["repositories"] == [] and a.components["mcp"] == []
    assert [w["code"] for w in a.components["warnings"]] == [code]


def test_unreadable_manifest_and_missing_manifest_declare_no_needs(tmp_path: Path) -> None:
    _put(tmp_path / "bad", {_CINNA: "{not json", "commands/go.md": "# go"})
    a = analyse_plugin_tree(tmp_path / "bad", {"name": "p"}, "claude")
    assert a.components["repositories"] == [] and a.components["mcp"] == []
    assert [w["code"] for w in a.components["warnings"]] == ["cinna_manifest_invalid"]

    _put(tmp_path / "none", {"commands/go.md": "# go"})
    a = analyse_plugin_tree(tmp_path / "none", {"name": "p"}, "claude")
    assert a.components["repositories"] == [] and a.components["mcp"] == []
    assert a.components["warnings"] == [] and a.components["has_cinna_manifest"] is False


def test_manifests_without_the_new_keys_are_unchanged_plus_two_empty_arrays(tmp_path: Path) -> None:
    """Plan §G regression: credentials, warnings and every other key as before."""
    slots, warnings = _cinna_slots(tmp_path / "ok", [_token_slot(description="GitHub token")])
    assert warnings == []
    assert slots == [
        {"slot": "api.example.com", "type": "api_token",
         "description": "GitHub token", "source": "plugin"}
    ]
    a = analyse_plugin_tree(tmp_path / "ok", {"name": "p"}, "claude")
    assert a.components == {
        "skills": [], "commands": [], "agents": [], "hooks": None,
        "mcp_servers": [], "lsp_servers": [],
        "credentials": slots, "repositories": [], "mcp": [],
        "has_cinna_manifest": True, "warnings": [], "manifest_version": None,
    }

    bad_slots, bad_warnings = _cinna_slots(tmp_path / "bad", [{"slot": "x y", "type": "api_token"}])
    assert bad_slots == []
    assert [w["code"] for w in bad_warnings] == ["cinna_manifest_invalid"]


def test_stored_components_always_carry_both_needs_keys_even_when_analysis_fails(
    tmp_path: Path,
) -> None:
    _put(tmp_path / "esc", {".claude-plugin/plugin.json": {"commands": "../outside"}})
    unsafe = analyse_plugin_tree(tmp_path / "esc", {"name": "p"}, "claude")
    assert unsafe.reason == "unsafe_path"

    _put(tmp_path / "big", {"commands/x.md": "x"})
    with open(tmp_path / "big" / "big.bin", "wb") as fh:
        fh.truncate(DEFAULT_MAX_TOTAL_BYTES + 1)
    too_large = analyse_plugin_tree(tmp_path / "big", {"name": "p"}, "claude")
    assert too_large.reason == "too_large"

    _put(tmp_path / "empty", {"README.md": "x"})
    empty = analyse_plugin_tree(tmp_path / "empty", {"name": "p"}, "claude")
    for a in (unsafe, too_large, empty):
        assert a.components["repositories"] == [], a.reason
        assert a.components["mcp"] == [], a.reason
