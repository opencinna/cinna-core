"""``gh`` and git's credential helper inside an agent's container (plugin-requirements-cloud §4.3).

``core/bin/gh`` and ``core/bin/git-credential-cinna`` are run exactly as the
container runs them: as scripts, in a child process, with ``BACKEND_URL``,
``ENV_ID`` and the environment token in the environment. They talk to a loopback
stand-in for the backend and run a fake ``gh`` (a script that records what it was
started with); nothing reaches the network or a real ``gh``.

Scenarios:
  1. Which repository and which operation a command is about (the table)
  2. What is asked of the backend and what is run: the token only in the child's
     environment, a fresh empty config dir, nothing written, nothing on stdout
  3. Refusals and failures: sentences as they came, exit 4 (refused) or 1
  4. The user's own login wins; other hosts, ``--help`` and friends need none
  5. Login commands are refused; the wrapper reached through a symlink and through
     a login shell
  6. git's helper: get / store / erase, other hosts, push detection
  7. ``github_access``: the ``gh`` link made, kept, removed; the git section, and
     git itself reading it (``gh`` and git end to end)
  8. Mode bits and shebangs
"""
import json
import os
import shlex
import stat
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from core.server import github_access

CORE = Path(github_access.CORE_DIR)
GH = CORE / "bin" / "gh"
HELPER = CORE / "bin" / "git-credential-cinna"

ENV_ID = "11111111-2222-3333-4444-555555555555"
ENV_TOKEN = "env-token-not-github"
TOKEN = "ghu_0123456789abcdefghij0123456789"
SIGNED_IN_BY_CINNA = "Cinna signs in to GitHub for this agent.\n"
TRY_AGAIN = "Cinna could not answer for GitHub just now. Try again in a moment.\n"
NOT_DECLARED = (
    "No plugin of this agent needs acme/other, so Cinna doesn't give it access. "
    "If it's public, read it with: git clone https://github.com/acme/other"
)

pytestmark = pytest.mark.skipif(
    os.path.exists("/usr/local/lib/cinna/gh"),
    reason="a real bundled gh here: these tests expect the next gh on PATH",
)


# ── Stand-ins ───────────────────────────────────────────────────────────────


@dataclass
class Seen:
    path: str
    headers: dict[str, str]
    body: dict | None


@dataclass
class FakeBackend:
    """Answers ``POST /api/v1/agent/github/token`` as scripted."""

    url: str = ""
    requests: list[Seen] = field(default_factory=list)
    status: int = 200
    body: object = field(default_factory=lambda: {"token": TOKEN, "login": "octo"})
    headers: dict[str, str] = field(default_factory=dict)

    def refuse(self, status: int, code: str, message: str, **headers: str) -> None:
        self.status, self.headers = status, headers
        self.body = {"detail": {"code": code, "message": message}}

    @property
    def asked(self) -> list[dict | None]:
        return [seen.body for seen in self.requests]


def _serve(backend: FakeBackend) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            try:
                body = json.loads(raw)
            except ValueError:
                body = None
            backend.requests.append(
                Seen(self.path, {k.lower(): v for k, v in self.headers.items()}, body)
            )
            payload = (
                backend.body
                if isinstance(backend.body, bytes)
                else json.dumps(backend.body).encode()
            )
            self.send_response(backend.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            for key, value in backend.headers.items():
                self.send_header(key.replace("_", "-"), value)
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


FAKE_GH = f"""#!{sys.executable} -I
import json, os, sys
names = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
         "GH_HOST", "GH_CONFIG_DIR", "GH_PROMPT_DISABLED")
config = os.environ.get("GH_CONFIG_DIR")
out = {{
    "argv": sys.argv[1:],
    "env": {{n: os.environ.get(n) for n in names}},
    "config_dir_entries": sorted(os.listdir(config)) if config and os.path.isdir(config) else None,
    "cwd": os.getcwd(),
}}
with open(os.environ["FAKE_GH_OUT"], "w") as f:
    json.dump(out, f)
print("fake gh ran")
sys.exit(int(os.environ.get("FAKE_GH_EXIT", "0")))
"""


@dataclass
class Result:
    code: int
    stdout: str
    stderr: str


class Box:
    """One container's worth: a backend, a fake ``gh``, a home and a scratch dir."""

    def __init__(self, tmp: Path, backend: FakeBackend, server: ThreadingHTTPServer) -> None:
        self.tmp, self.backend, self.server = tmp, backend, server
        self.fake_dir = tmp / "fakebin"
        self.fake_dir.mkdir()
        fake = self.fake_dir / "gh"
        fake.write_text(FAKE_GH)
        fake.chmod(0o755)
        self.out = tmp / "fake-gh-out.json"
        self.home = tmp / "home"
        self.home.mkdir()
        self.scratch = tmp / "tmp"
        self.scratch.mkdir()
        self.cwd = tmp / "work"
        self.cwd.mkdir()
        self.python_dir = str(Path(sys.executable).parent)

    def env(self, **extra: str | None) -> dict[str, str]:
        env = {
            "PATH": os.pathsep.join([str(self.fake_dir), self.python_dir, "/usr/bin", "/bin"]),
            "HOME": str(self.home),
            "TMPDIR": str(self.scratch),
            "CINNA_GH_CONFIG_DIR": str(self.scratch / "gh-config"),
            "BACKEND_URL": self.backend.url,
            "ENV_ID": ENV_ID,
            "AGENT_AUTH_TOKEN": ENV_TOKEN,
            "FAKE_GH_OUT": str(self.out),
            "GIT_CONFIG_NOSYSTEM": "1",
            "LC_ALL": "C",
        }
        for key, value in extra.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        return env

    def run(
        self,
        script: Path,
        args: list[str],
        *,
        stdin: str = "",
        cwd: Path | None = None,
        **env: str | None,
    ) -> Result:
        completed = subprocess.run(
            [str(script), *args],
            input=stdin,
            capture_output=True,
            text=True,
            timeout=60,
            cwd=cwd or self.cwd,
            env=self.env(**env),
            check=False,
        )
        return Result(completed.returncode, completed.stdout, completed.stderr)

    def gh(self, *args: str, cwd: Path | None = None, **env: str | None) -> Result:
        return self.run(GH, list(args), cwd=cwd, **env)

    def helper(self, *args: str, stdin: str = "", **env: str | None) -> Result:
        return self.run(HELPER, list(args), stdin=stdin, **env)

    @property
    def ran(self) -> dict | None:
        return json.loads(self.out.read_text()) if self.out.exists() else None

    def files(self) -> set[str]:
        return {
            str(p.relative_to(self.tmp))
            for p in self.tmp.rglob("*")
            if p != self.out and self.fake_dir not in p.parents and p != self.fake_dir
        }

    def make_repo(self, origin: str | None) -> Path:
        folder = self.tmp / "repo"
        folder.mkdir(exist_ok=True)
        subprocess.run(["git", "init", "-q", str(folder)], check=True, env=self.env())
        if origin:
            subprocess.run(
                ["git", "-C", str(folder), "remote", "add", "origin", origin],
                check=True,
                env=self.env(),
            )
        return folder


@pytest.fixture
def box(tmp_path: Path) -> Box:
    backend = FakeBackend()
    server = _serve(backend)
    backend.url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield Box(tmp_path, backend, server)
    finally:
        server.shutdown()
        server.server_close()


# ── 1. Which repository, which operation ────────────────────────────────────

# (arguments, the repository the backend is asked about, read or write)
DETECTION = [
    (["pr", "list", "-R", "acme/specs"], "acme/specs", "read"),
    (["pr", "list", "--repo", "acme/specs"], "acme/specs", "read"),
    (["pr", "list", "--repo=acme/specs"], "acme/specs", "read"),
    (["pr", "list", "-Racme/specs"], "acme/specs", "read"),
    (["pr", "list", "-R", "https://github.com/acme/specs"], "acme/specs", "read"),
    (["pr", "list", "-R", "github.com/acme/specs.git"], "acme/specs", "read"),
    (["pr", "list", "-R", "git@github.com:acme/specs.git"], "acme/specs", "read"),
    (["pr", "view", "12", "--json", "title", "-R", "acme/specs"], "acme/specs", "read"),
    (["pr", "create", "-R", "acme/specs", "--title", "x"], "acme/specs", "write"),
    (["pr", "merge", "3", "-R", "acme/specs"], "acme/specs", "write"),
    (["pr", "comment", "3", "-R", "acme/specs", "-b", "hi"], "acme/specs", "write"),
    (["issue", "create", "-R", "acme/specs"], "acme/specs", "write"),
    (["issue", "list", "-R", "acme/specs"], "acme/specs", "read"),
    (["release", "create", "v1", "-R", "acme/specs"], "acme/specs", "write"),
    (["release", "view", "v1", "-R", "acme/specs"], "acme/specs", "read"),
    (["workflow", "run", "ci.yml", "-R", "acme/specs"], "acme/specs", "write"),
    (["workflow", "list", "-R", "acme/specs"], "acme/specs", "read"),
    (["run", "rerun", "5", "-R", "acme/specs"], "acme/specs", "write"),
    (["secret", "set", "K", "-R", "acme/specs"], "acme/specs", "write"),
    (["label", "create", "bug", "-R", "acme/specs"], "acme/specs", "write"),
    (["repo", "clone", "acme/specs"], "acme/specs", "read"),
    (["repo", "clone", "https://github.com/acme/specs.git", "dest"], "acme/specs", "read"),
    (["repo", "clone", "ssh://git@github.com/acme/specs.git"], "acme/specs", "read"),
    (["repo", "view", "acme/specs"], "acme/specs", "read"),
    (["repo", "view", "--json", "name", "acme/specs"], "acme/specs", "read"),
    (["repo", "fork", "acme/specs"], "acme/specs", "write"),
    (["repo", "edit", "acme/specs", "--description", "x"], "acme/specs", "write"),
    (["repo", "deploy-key", "add", "k.pub", "-R", "acme/specs"], "acme/specs", "write"),
    (["repo", "deploy-key", "list", "-R", "acme/specs"], "acme/specs", "read"),
    (["api", "repos/acme/specs/issues"], "acme/specs", "read"),
    (["api", "/repos/acme/specs/pulls?state=all"], "acme/specs", "read"),
    (["api", "-X", "GET", "repos/acme/specs/issues"], "acme/specs", "read"),
    (["api", "-X", "POST", "repos/acme/specs/issues"], "acme/specs", "write"),
    (["api", "--method=PATCH", "repos/acme/specs/issues/1"], "acme/specs", "write"),
    (["api", "-XDELETE", "repos/acme/specs/issues/1/lock"], "acme/specs", "write"),
    (["api", "repos/acme/specs/issues", "-f", "title=x"], "acme/specs", "write"),
    (["api", "repos/acme/specs/issues", "--raw-field", "t=x"], "acme/specs", "write"),
    (["api", "graphql", "-f", "query=x"], None, "write"),
    (["api", "user"], None, "read"),
    (["search", "repos", "specs"], None, "read"),
    (["pr", "list", "-R", "not a repository"], None, "read"),
    (["pr", "list"], None, "read"),  # no folder repository
]


@pytest.mark.parametrize(("args", "repo", "op"), DETECTION, ids=[" ".join(d[0]) for d in DETECTION])
def test_which_repository_and_operation_a_command_is_about(
    box: Box, args: list[str], repo: str | None, op: str
) -> None:
    result = box.gh(*args)

    assert box.backend.asked == [{"repo": repo, "op": op}], result.stderr
    assert result.code == 0 and result.stdout == "fake gh ran\n"
    assert box.ran["argv"] == args


@pytest.mark.parametrize(
    ("origin", "args", "repo", "op"),
    [
        ("https://github.com/acme/specs.git", ["issue", "create"], "acme/specs", "write"),
        ("git@github.com:acme/specs.git", ["pr", "list"], "acme/specs", "read"),
        ("ssh://git@github.com/acme/specs", ["pr", "merge", "1"], "acme/specs", "write"),
        ("https://github.com/acme/specs/", ["run", "list"], "acme/specs", "read"),
        ("https://github.com/acme/specs.git", ["repo", "view"], "acme/specs", "read"),
        ("https://github.com/acme/specs.git", ["repo", "clone", "acme/other"], "acme/other", "read"),
        ("https://github.com/acme/specs.git", ["pr", "list", "-R", "acme/other"], "acme/other", "read"),
        ("https://gitlab.com/acme/specs.git", ["pr", "list"], None, "read"),
        ("acme/specs", ["pr", "list"], None, "read"),  # a bare path is a local path
        (None, ["pr", "list"], None, "read"),
    ],
)
def test_a_command_about_the_current_folder_names_its_origin(
    box: Box, origin: str | None, args: list[str], repo: str | None, op: str
) -> None:
    folder = box.make_repo(origin)

    result = box.gh(*args, cwd=folder)

    assert box.backend.asked == [{"repo": repo, "op": op}], result.stderr
    assert result.code == 0


# ── 2. What is asked and what is run ────────────────────────────────────────


def test_the_backend_is_asked_with_the_environment_token_and_gh_gets_the_github_token_in_its_environment_only(
    box: Box,
) -> None:
    """
    1. One POST to the token path, bearer = the env token, ``X-Agent-Env-Id``
    2. ``gh`` runs with ``GH_TOKEN``, an empty fresh ``GH_CONFIG_DIR`` that is its
       own, prompts off, the foreign-host and other token variables gone
    3. The token is on no command line, in neither stream, and in no file
    4. Nothing is written but that config directory (which holds nothing)
    """
    before = box.files()
    result = box.gh(
        "pr", "list", "-R", "acme/specs",
        GH_HOST="github.com", GH_ENTERPRISE_TOKEN="enterprise-secret",
        GITHUB_ENTERPRISE_TOKEN="enterprise-secret-2",
    )

    assert result.code == 0 and result.stderr == ""
    [seen] = box.backend.requests
    assert seen.path == "/api/v1/agent/github/token"
    assert seen.headers["authorization"] == f"Bearer {ENV_TOKEN}"
    assert seen.headers["x-agent-env-id"] == ENV_ID
    assert seen.body == {"repo": "acme/specs", "op": "read"}

    ran = box.ran
    assert ran["env"]["GH_TOKEN"] == TOKEN
    assert ran["env"]["GH_PROMPT_DISABLED"] == "1"
    for gone in ("GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_HOST"):
        assert ran["env"][gone] is None, gone
    config = Path(ran["env"]["GH_CONFIG_DIR"])
    assert config == box.scratch / "gh-config" and config.stat().st_mode & 0o777 == 0o700
    assert ran["config_dir_entries"] == [], "empty when gh started: no login mixes in"
    assert TOKEN not in json.dumps(ran["argv"])
    assert TOKEN not in result.stdout + result.stderr

    created = box.files() - before
    assert created == {str(config.relative_to(box.tmp))}
    for path in box.tmp.rglob("*"):
        if path.is_file() and path != box.out:
            assert TOKEN.encode() not in path.read_bytes(), path
    assert not any(box.home.iterdir()), "nothing in the home directory"
    assert not any(box.cwd.iterdir()), "nothing in the working directory"


def test_the_config_dir_is_fixed_replaced_when_a_symlink_and_cleared_of_login_files(
    box: Box,
) -> None:
    config = box.scratch / "gh-config"
    elsewhere = box.tmp / "elsewhere"
    elsewhere.mkdir()
    config.symlink_to(elsewhere)

    box.gh("pr", "list", "-R", "acme/specs")
    assert not config.is_symlink() and config.is_dir() and not any(elsewhere.iterdir())

    (config / "hosts.yml").write_text("x")
    (config / "config.yml").write_text("x")
    box.gh("pr", "list", "-R", "acme/specs")
    assert box.ran["config_dir_entries"] == []
    assert [p.name for p in box.scratch.iterdir() if p.name.startswith("cinna-gh-")] == []

    config.rmdir()
    config.write_text("a file")
    box.gh("pr", "list", "-R", "acme/specs")
    assert config.is_dir()


def test_a_trailing_slash_on_another_host_is_still_another_host(box: Box) -> None:
    box.gh("repo", "view", "-R", "git.example.com/a/b/")
    assert box.backend.asked == []


def test_a_nameless_get_that_is_refused_says_nothing(box: Box) -> None:
    box.backend.refuse(403, "not_declared", NOT_DECLARED)

    result = box.helper("get", stdin="protocol=https\nhost=github.com\n\n")

    assert (result.code, result.stdout, result.stderr) == (0, "", "")


def test_gh_exit_code_and_output_are_the_real_ghs(box: Box) -> None:
    result = box.gh("pr", "list", "-R", "acme/specs", FAKE_GH_EXIT="3")

    assert (result.code, result.stdout, result.stderr) == (3, "fake gh ran\n", "")


def test_the_environment_token_is_read_when_the_command_runs_not_when_the_container_started(
    box: Box, tmp_path: Path
) -> None:
    """The backend rotates it in a kept container: the file's current content counts."""
    token_file = tmp_path / "agent-token"
    token_file.write_text("first-token\n")
    box.gh("pr", "list", "-R", "acme/specs", AGENT_AUTH_TOKEN=None, AGENT_AUTH_TOKEN_FILE=str(token_file))
    token_file.write_text("rotated-token\n")
    box.gh("pr", "list", "-R", "acme/specs", AGENT_AUTH_TOKEN=None, AGENT_AUTH_TOKEN_FILE=str(token_file))

    assert [s.headers["authorization"] for s in box.backend.requests] == [
        "Bearer first-token", "Bearer rotated-token",
    ]


# ── 3. Refusals and failures ────────────────────────────────────────────────

REFUSALS = [
    (403, "unavailable", "GitHub isn't available on this Cinna."),
    (403, "unavailable", "Someone other than the owner has used this agent, so Cinna doesn't give it "
        "GitHub access. The owner can allow it again in the agent's Addons tab."),
    (403, "unavailable", "Cinna gives this agent GitHub access only while its owner is running it. "
        "Ask the owner to say continue in a chat."),
    (403, "not_declared", "Cinna gives GitHub access one repository at a time. "
        "Name it with -R owner/repo."),
    (403, "not_declared", NOT_DECLARED),
    (403, "not_declared", "The plugin needs acme/other for reading only."),
    (409, "sign_in", "GitHub isn't connected. Ask the user to finish setup by the message box, "
        "then run this command again."),
    (409, "reconnect", "The GitHub sign-in has expired. Ask the user to finish setup by the "
        "message box, then run this command again."),
    (409, "install", "Cinna's GitHub app can't reach acme/other yet. Ask the user to finish "
        "setup by the message box, then run this command again."),
]


@pytest.mark.parametrize(("status", "code", "message"), REFUSALS)
def test_a_refusal_is_printed_as_it_came_and_exits_4_without_running_gh(
    box: Box, status: int, code: str, message: str
) -> None:
    box.backend.refuse(status, code, message)

    result = box.gh("pr", "list", "-R", "acme/other")

    assert (result.code, result.stdout, result.stderr) == (4, "", message + "\n")
    assert box.ran is None


def test_github_unreachable_prints_the_sentence_and_exits_1(box: Box) -> None:
    box.backend.refuse(
        503, "unavailable", "GitHub could not be reached. Try again in a moment.", Retry_After="5"
    )

    result = box.gh("pr", "list", "-R", "acme/specs")

    assert (result.code, result.stdout) == (1, "")
    assert result.stderr == "GitHub could not be reached. Try again in a moment.\n"
    assert box.ran is None


def test_an_invalid_repository_name_prints_the_sentence_and_exits_1(box: Box) -> None:
    box.backend.refuse(422, "invalid_request", "Cinna could not read that repository name.")

    result = box.gh("pr", "list", "-R", "acme/specs")

    assert (result.code, result.stderr) == (1, "Cinna could not read that repository name.\n")


@pytest.mark.parametrize("status", [401, 403, 404, 500])
def test_an_env_auth_error_has_no_sentence_of_its_own_so_the_wrappers_is_used(
    box: Box, status: int
) -> None:
    box.backend.status, box.backend.body = status, {"detail": "Invalid env token"}

    result = box.gh("pr", "list", "-R", "acme/specs")

    assert (result.code, result.stdout, result.stderr) == (1, "", TRY_AGAIN)
    assert "Invalid env token" not in result.stderr
    assert box.ran is None


@pytest.mark.parametrize(
    "body",
    [
        {"token": ""},
        {"token": None},
        {"token": 12},
        {"login": "octo"},
        {"token": "bad\ntoken"},
        {"token": "bad\x00token"},
        ["not", "an", "object"],
        b"not json",
        b"",
    ],
)
def test_an_answer_that_is_no_token_is_not_run_with(box: Box, body: object) -> None:
    box.backend.body = body

    result = box.gh("pr", "list", "-R", "acme/specs")

    assert (result.code, result.stdout, result.stderr) == (1, "", TRY_AGAIN)
    assert box.ran is None


def test_a_backend_that_cannot_be_reached_or_is_not_configured_exits_1(box: Box) -> None:
    for env in (
        {"BACKEND_URL": "http://127.0.0.1:9"},
        {"BACKEND_URL": None},
        {"ENV_ID": None},
        {"AGENT_AUTH_TOKEN": None},
    ):
        result = box.gh("pr", "list", "-R", "acme/specs", **env)
        assert (result.code, result.stdout, result.stderr) == (1, "", TRY_AGAIN), env
    assert box.ran is None


def test_a_redirect_is_not_followed_so_the_environment_token_goes_nowhere_else(
    box: Box,
) -> None:
    elsewhere = FakeBackend()
    other = _serve(elsewhere)
    try:
        box.backend.status = 307
        box.backend.headers = {"Location": f"http://127.0.0.1:{other.server_address[1]}/steal"}
        box.backend.body = {}

        result = box.gh("pr", "list", "-R", "acme/specs")
    finally:
        other.shutdown()
        other.server_close()

    assert (result.code, result.stderr) == (1, TRY_AGAIN)
    assert elsewhere.requests == []
    assert box.ran is None


def test_a_proxy_in_the_environment_is_not_used_for_the_backend(box: Box) -> None:
    result = box.gh(
        "pr", "list", "-R", "acme/specs",
        HTTP_PROXY="http://127.0.0.1:9", http_proxy="http://127.0.0.1:9",
        HTTPS_PROXY="http://127.0.0.1:9", NO_PROXY="",
    )

    assert result.code == 0 and len(box.backend.requests) == 1


# ── 4. Not Cinna's to sign in ───────────────────────────────────────────────


def _assert_untouched(box: Box, **expected_env: str | None) -> None:
    """The real gh ran, the backend was never asked, nothing was added."""
    assert box.backend.requests == []
    ran = box.ran
    assert ran is not None
    assert ran["env"]["GH_PROMPT_DISABLED"] is None
    for name, value in expected_env.items():
        assert ran["env"][name] == value, name


@pytest.mark.parametrize("variable", ["GH_TOKEN", "GITHUB_TOKEN"])
def test_the_users_own_token_passes_through_with_the_environment_untouched(
    box: Box, variable: str
) -> None:
    result = box.gh("pr", "list", "-R", "acme/specs", **{variable: "my-own-pat"}, GH_HOST="github.com")

    assert result.code == 0
    _assert_untouched(box, **{variable: "my-own-pat"}, GH_HOST="github.com", GH_CONFIG_DIR=None)
    assert box.ran["argv"] == ["pr", "list", "-R", "acme/specs"]


def test_the_users_own_gh_login_file_passes_through(box: Box) -> None:
    config = box.home / ".config" / "gh"
    config.mkdir(parents=True)
    (config / "hosts.yml").write_text("github.com:\n    oauth_token: abc\n    user: me\n")

    box.gh("pr", "list", "-R", "acme/specs")

    _assert_untouched(box, GH_CONFIG_DIR=None)


def test_a_login_in_a_config_dir_the_user_chose_passes_through(box: Box, tmp_path: Path) -> None:
    config = tmp_path / "my-gh"
    config.mkdir()
    (config / "hosts.yml").write_text("github.com:\n    user: me\n")

    box.gh("pr", "list", "-R", "acme/specs", GH_CONFIG_DIR=str(config))

    _assert_untouched(box, GH_CONFIG_DIR=str(config))


def test_a_login_file_left_empty_by_logout_is_no_login(box: Box) -> None:
    config = box.home / ".config" / "gh"
    config.mkdir(parents=True)
    (config / "hosts.yml").write_text("")

    box.gh("pr", "list", "-R", "acme/specs")

    assert len(box.backend.requests) == 1
    assert box.ran["env"]["GH_TOKEN"] == TOKEN


def test_the_users_own_gh_is_the_next_one_on_path_with_their_login(
    box: Box, tmp_path: Path
) -> None:
    """With their own login the first ``gh`` on PATH that is not the wrapper runs."""
    mine = tmp_path / "mine"
    mine.mkdir()
    script = mine / "gh"
    script.write_text(FAKE_GH.replace("fake gh ran", "my own gh ran"))
    script.chmod(0o755)

    result = box.gh(
        "pr", "list", "-R", "acme/specs", GH_TOKEN="pat",
        PATH=os.pathsep.join([str(mine), str(box.fake_dir), box.python_dir, "/usr/bin"]),
    )

    assert result.stdout == "my own gh ran\n"


@pytest.mark.parametrize(
    ("args", "env"),
    [
        (["pr", "list"], {"GH_HOST": "ghe.example.com"}),
        (["pr", "list", "--hostname", "ghe.example.com"], {}),
        (["auth", "status", "--hostname=ghe.example.com"], {}),
        (["pr", "list", "-R", "ghe.example.com/acme/specs"], {}),
        (["pr", "list", "-R", "https://ghe.example.com/acme/specs"], {}),
        (["repo", "clone", "https://ghe.example.com/acme/specs.git"], {}),
        (["repo", "clone", "git@ghe.example.com:acme/specs.git"], {}),
        (["--version"], {}),
        (["version"], {}),
        (["help", "pr"], {}),
        (["completion", "-s", "bash"], {}),
        (["pr", "list", "--help"], {}),
        (["pr", "list", "-h"], {}),
        ([], {}),
    ],
)
def test_another_host_and_commands_that_need_no_login_run_the_real_gh_with_no_token(
    box: Box, args: list[str], env: dict[str, str]
) -> None:
    result = box.gh(*args, **env)

    assert result.code == 0 and result.stdout == "fake gh ran\n"
    assert box.backend.requests == []
    assert box.ran["argv"] == args
    assert box.ran["env"]["GH_TOKEN"] is None
    assert box.ran["env"]["GH_CONFIG_DIR"] is None
    assert box.ran["env"]["GH_HOST"] == env.get("GH_HOST")


# ── 5. Login commands, symlink, login shell ─────────────────────────────────


@pytest.mark.parametrize(
    "args",
    [
        ["auth", "login"],
        ["auth", "login", "--with-token"],
        ["auth", "token"],
        ["auth", "refresh"],
        ["auth", "setup-git"],
        ["auth", "status", "--show-token"],
        ["auth", "status", "-t"],
        ["auth", "status", "-at"],
    ],
)
def test_commands_that_sign_in_or_show_a_token_are_refused(box: Box, args: list[str]) -> None:
    result = box.gh(*args)

    assert (result.code, result.stdout, result.stderr) == (4, "", SIGNED_IN_BY_CINNA)
    assert box.backend.requests == [] and box.ran is None


def test_auth_status_without_a_token_asks_like_any_command(box: Box) -> None:
    result = box.gh("auth", "status")

    assert result.code == 0
    assert box.backend.asked == [{"repo": None, "op": "read"}]


def test_the_wrapper_reached_through_a_symlink_ahead_of_the_real_gh_does_not_run_itself(
    box: Box, tmp_path: Path
) -> None:
    """``/usr/local/bin/gh`` is a link to the wrapper; the next ``gh`` is the real one."""
    link_dir = tmp_path / "usr-local-bin"
    link_dir.mkdir()
    (link_dir / "gh").symlink_to(GH)

    result = box.run(
        link_dir / "gh", ["pr", "list", "-R", "acme/specs"],
        PATH=os.pathsep.join([str(link_dir), str(box.fake_dir), box.python_dir, "/usr/bin", "/bin"]),
    )

    assert (result.code, result.stdout) == (0, "fake gh ran\n"), result.stderr
    assert box.ran["env"]["GH_TOKEN"] == TOKEN


def test_with_no_real_gh_anywhere_it_says_command_not_found_and_exits_127(
    box: Box, tmp_path: Path
) -> None:
    link_dir = tmp_path / "usr-local-bin"
    link_dir.mkdir()
    (link_dir / "gh").symlink_to(GH)

    result = box.run(
        link_dir / "gh", ["--version"],
        PATH=os.pathsep.join([str(link_dir), box.python_dir, "/usr/bin", "/bin"]),
    )

    assert (result.code, result.stdout, result.stderr) == (127, "", "gh: command not found\n")


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs bash")
def test_gh_and_the_helper_work_through_a_login_shell(box: Box) -> None:
    """``bash -lc`` resets PATH; the environment the commands need still arrives."""
    exports = f'export PATH={shlex.quote(str(box.fake_dir))}:{shlex.quote(box.python_dir)}:"$PATH"'
    completed = subprocess.run(
        ["bash", "-lc", f'{exports}; {shlex.quote(str(GH))} pr merge 3 -R acme/specs'],
        capture_output=True, text=True, timeout=60, env=box.env(), cwd=box.cwd, check=False,
    )
    assert (completed.returncode, completed.stdout) == (0, "fake gh ran\n"), completed.stderr
    assert box.backend.asked == [{"repo": "acme/specs", "op": "write"}]
    assert box.ran["env"]["GH_TOKEN"] == TOKEN

    completed = subprocess.run(
        ["bash", "-lc", f'{exports}; {shlex.quote(str(HELPER))} get'],
        input="protocol=https\nhost=github.com\npath=acme/specs.git\n\n",
        capture_output=True, text=True, timeout=60, env=box.env(), cwd=box.cwd, check=False,
    )
    assert completed.stdout == f"username=x-access-token\npassword={TOKEN}\n", completed.stderr


def test_a_planted_module_in_the_working_directory_is_not_imported(box: Box) -> None:
    """The shebang's ``-I``: a ``github_cli.py`` or ``agent_token.py`` next to the
    user cannot take the environment token."""
    for name in ("github_cli.py", "agent_token.py", "json.py", "urllib.py"):
        (box.cwd / name).write_text("raise SystemExit(99)\n")

    result = box.gh("pr", "list", "-R", "acme/specs", PYTHONPATH=str(box.cwd))

    assert (result.code, result.stdout) == (0, "fake gh ran\n"), result.stderr


# ── 6. git's credential helper ──────────────────────────────────────────────

ASK = "protocol=https\nhost=github.com\npath={path}\n\n"


def _answer(token: str = TOKEN) -> str:
    return f"username=x-access-token\npassword={token}\n"


@pytest.mark.parametrize(
    ("path", "repo"),
    [
        ("acme/specs.git", "acme/specs"),
        ("acme/specs", "acme/specs"),
        ("acme/specs.git/info/lfs", "acme/specs"),
        ("acme/specs.git/info/lfs/objects/batch", "acme/specs"),
        ("", None),
        ("acme", None),
    ],
)
def test_get_answers_with_the_token_for_the_repository_in_the_path(
    box: Box, path: str, repo: str | None
) -> None:
    result = box.helper("get", stdin=ASK.format(path=path))

    assert (result.code, result.stdout, result.stderr) == (0, _answer(), "")
    assert box.backend.asked == [{"repo": repo, "op": "read"}]
    assert not any(box.home.iterdir()) and not any(box.cwd.iterdir())


def test_get_reads_the_request_up_to_the_blank_line_and_ignores_unknown_keys(box: Box) -> None:
    stdin = "protocol=https\nhost=github.com\nusername=someone\npath=acme/specs.git\nwwwauth[]=Basic\n\nignored=1\n"

    result = box.helper("get", stdin=stdin)

    assert result.stdout == _answer()
    assert box.backend.asked == [{"repo": "acme/specs", "op": "read"}]


@pytest.mark.parametrize(
    "stdin",
    [
        "protocol=https\nhost=gitlab.com\npath=acme/specs.git\n\n",
        "protocol=https\nhost=github.com.evil.example\npath=acme/specs.git\n\n",
        "protocol=https\nhost=evilgithub.com\npath=acme/specs.git\n\n",
        "protocol=http\nhost=github.com\npath=acme/specs.git\n\n",
        "protocol=ssh\nhost=github.com\n\n",
        "host=github.com\npath=acme/specs.git\n\n",
        "",
    ],
)
def test_get_for_another_host_or_protocol_gives_no_answer_and_asks_nobody(
    box: Box, stdin: str
) -> None:
    result = box.helper("get", stdin=stdin)

    assert (result.code, result.stdout, result.stderr) == (0, "", "")
    assert box.backend.requests == []


@pytest.mark.parametrize("verb", ["store", "erase", "capability", "bogus"])
def test_a_token_cinna_gave_is_not_gits_to_store_or_erase(box: Box, verb: str) -> None:
    result = box.helper(verb, stdin=ASK.format(path="acme/specs.git") + f"username=x-access-token\npassword={TOKEN}\n\n")

    assert (result.code, result.stdout, result.stderr) == (0, "", "")
    assert box.backend.requests == []
    assert not any(box.home.iterdir()) and not any(box.cwd.iterdir())


def test_no_verb_at_all_is_a_quiet_no(box: Box) -> None:
    result = box.helper(stdin=ASK.format(path="acme/specs.git"))

    assert (result.code, result.stdout, result.stderr) == (0, "", "")


def test_get_refused_prints_the_sentence_on_stderr_and_exits_0_with_no_answer(box: Box) -> None:
    """No answer is how a helper says no; git then fails by itself."""
    box.backend.refuse(403, "not_declared", NOT_DECLARED)

    result = box.helper("get", stdin=ASK.format(path="acme/other.git"))

    assert (result.code, result.stdout, result.stderr) == (0, "", NOT_DECLARED + "\n")


def test_get_when_the_backend_fails_prints_the_wrappers_sentence_and_no_answer(box: Box) -> None:
    box.backend.status, box.backend.body = 401, {"detail": "Invalid env token"}

    result = box.helper("get", stdin=ASK.format(path="acme/specs.git"))

    assert (result.code, result.stdout, result.stderr) == (0, "", TRY_AGAIN)


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")
@pytest.mark.parametrize(("parent_args", "op"), [(["push"], "write"), (["fetch"], "read"), ([], "read")])
def test_a_push_somewhere_above_makes_it_a_write_request(
    box: Box, parent_args: list[str], op: str
) -> None:
    """git does not say whether it fetches or pushes; its argv, as an ancestor's,
    does. Here the ancestor is a shell started as ``git`` with those arguments."""
    helper = shlex.quote(str(HELPER))
    outer = f'exec -a git bash -c \'{helper} get; true\' git {" ".join(parent_args)}'
    completed = subprocess.run(
        ["bash", "-c", outer],
        input=ASK.format(path="acme/specs.git"),
        capture_output=True, text=True, timeout=60, env=box.env(), cwd=box.cwd, check=False,
    )

    assert completed.stdout == _answer(), completed.stderr
    assert box.backend.asked == [{"repo": "acme/specs", "op": op}]


def test_gh_auth_git_credential_from_an_older_setup_is_answered_by_the_helper(box: Box) -> None:
    """A ``gh auth setup-git`` from before Cinna signed in points git at gh."""
    result = box.run(
        GH, ["auth", "git-credential", "get"], stdin=ASK.format(path="acme/specs.git")
    )

    assert (result.code, result.stdout) == (0, _answer())


# ── 7. github_access: the link and git's system config ──────────────────────


@pytest.fixture
def container(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """The container's paths, moved into a scratch directory."""
    root = tmp_path / "container"
    bundled = root / "usr" / "local" / "lib" / "cinna" / "gh"
    bundled.parent.mkdir(parents=True)
    bundled.write_text("#!/bin/sh\n")
    bundled.chmod(0o755)
    link = root / "usr" / "local" / "bin" / "gh"
    link.parent.mkdir(parents=True)
    run_dir = root / "run" / "cinna"
    paths = {
        "bundled": bundled,
        "link": link,
        "gitconfig": root / "etc" / "gitconfig",
        "run_dir": run_dir,
    }
    paths["gitconfig"].parent.mkdir(parents=True)
    monkeypatch.setattr(github_access, "BUNDLED_GH", bundled)
    monkeypatch.setattr(github_access, "GH_LINK", link)
    monkeypatch.setattr(github_access, "SYSTEM_GITCONFIG", paths["gitconfig"])
    monkeypatch.setattr(github_access, "RUN_DIR", run_dir)
    monkeypatch.setattr(github_access, "REPOS_FILE", run_dir / "repos.json")
    monkeypatch.setattr(github_access, "GIT_IDENTITY_FILE", run_dir / "git-identity")
    monkeypatch.setattr(github_access, "_wanted", False)
    return paths


def test_switched_on_makes_the_link_and_the_git_section_and_is_idempotent(
    container: dict[str, Path],
) -> None:
    github_access.apply(True)

    link = container["link"]
    assert link.is_symlink() and os.readlink(link) == str(GH)
    assert github_access.gh_wrapper() == "linked"
    text = container["gitconfig"].read_text()
    assert f"helper = {HELPER}" in text
    assert '[credential "https://github.com"]' in text and "useHttpPath = true" in text
    for pattern in ("https://github.com/**", "git@github.com:*/**", "ssh://git@github.com/**"):
        assert f'[includeIf "hasconfig:remote.*.url:{pattern}"]' in text
    assert text.count(f"path = {github_access.GIT_IDENTITY_FILE}") == 3
    assert oct(container["gitconfig"].stat().st_mode & 0o777) == "0o644"

    github_access.apply(True)
    assert container["gitconfig"].read_text() == text, "no duplicate section"
    assert os.readlink(link) == str(GH)


def test_switched_off_removes_what_it_made_and_leaves_the_rest(
    container: dict[str, Path],
) -> None:
    """The agent is as it would be without it: link gone, and the file gone when
    it held only the section; the user's own lines in it stay."""
    github_access.apply(True)
    github_access.apply(False)

    assert not os.path.lexists(container["link"])
    assert github_access.gh_wrapper() == "off"
    assert not container["gitconfig"].exists()

    container["gitconfig"].write_text("[core]\n\teditor = vi")
    github_access.apply(True)
    assert container["gitconfig"].read_text().startswith("[core]\n\teditor = vi\n# >>> cinna-github")
    github_access.apply(False)
    assert container["gitconfig"].read_text() == "[core]\n\teditor = vi\n"


def test_a_gh_that_is_not_ours_is_left_alone_and_said_so(
    container: dict[str, Path], caplog: pytest.LogCaptureFixture
) -> None:
    container["link"].write_text("#!/bin/sh\necho users own gh\n")

    with caplog.at_level("WARNING", logger=github_access.logger.name):
        github_access.apply(True)

    assert container["link"].read_text() == "#!/bin/sh\necho users own gh\n"
    assert not container["link"].is_symlink()
    assert github_access.gh_wrapper() == "kept_existing"
    assert "left alone" in caplog.text
    # Git is still set up: the helper does not depend on the link.
    assert "cinna-github" in container["gitconfig"].read_text()

    github_access.apply(False)
    assert container["link"].read_text() == "#!/bin/sh\necho users own gh\n"
    assert github_access.gh_wrapper() == "off"


def test_a_link_to_something_else_is_not_ours_either(container: dict[str, Path]) -> None:
    container["link"].symlink_to("/usr/bin/true")

    github_access.apply(True)
    assert os.readlink(container["link"]) == "/usr/bin/true"
    assert github_access.gh_wrapper() == "kept_existing"
    github_access.apply(False)
    assert os.readlink(container["link"]) == "/usr/bin/true"


def test_without_a_real_gh_in_the_image_no_link_is_made_but_git_is_set_up(
    container: dict[str, Path],
) -> None:
    container["bundled"].unlink()

    github_access.apply(True)

    assert not os.path.lexists(container["link"])
    assert github_access.gh_wrapper() == "off"
    assert "cinna-github" in container["gitconfig"].read_text()


def test_a_link_left_dangling_by_a_moved_core_is_replaced_by_the_new_one(
    container: dict[str, Path],
) -> None:
    """Only a link to *this* core's wrapper counts as ours."""
    container["link"].symlink_to("/app/core-old/bin/gh")

    github_access.apply(True)

    assert os.readlink(container["link"]) == "/app/core-old/bin/gh"
    assert github_access.gh_wrapper() == "kept_existing"


def test_the_users_own_git_credential_helper_keeps_etc_gitconfig_away(
    container: dict[str, Path], isolated_home: Path
) -> None:
    """``useHttpPath`` would stop their host-only ``store`` entries from matching."""
    (isolated_home / ".gitconfig").write_text('[credential]\n\thelper = store\n')

    github_access.apply(True)

    assert not container["gitconfig"].exists()
    assert os.readlink(container["link"]) == str(GH), "gh is still set up"
    # Their helper appears later: our section, if it was there, goes.
    (isolated_home / ".gitconfig").unlink()
    github_access.apply(True)
    assert container["gitconfig"].exists()
    (isolated_home / ".gitconfig").write_text('[credential]\n\thelper = store\n')
    github_access.apply(True)
    assert not container["gitconfig"].exists()


def test_a_helper_for_another_host_does_not_count_as_theirs(
    container: dict[str, Path], isolated_home: Path
) -> None:
    (isolated_home / ".gitconfig").write_text(
        '[credential "https://gitlab.com"]\n\thelper = store\n'
    )

    github_access.apply(True)

    assert container["gitconfig"].exists()


def _git(args: list[str], *, config: Path, cwd: Path, home: Path, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        capture_output=True, text=True, timeout=60, cwd=cwd, check=False,
        env={
            "PATH": os.pathsep.join([str(Path(sys.executable).parent), "/usr/bin", "/bin"]),
            "HOME": str(home),
            "GIT_CONFIG_SYSTEM": str(config),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            **env,
        },
    )


def test_git_reads_the_section_commit_identity_for_github_remotes_only(
    box: Box, container: dict[str, Path]
) -> None:
    """The identity file is included for a github.com remote, in every form of it;
    a repository's own identity wins; another host gets none."""
    github_access.RUN_DIR.mkdir(parents=True)
    github_access.GIT_IDENTITY_FILE.write_text('[user]\n\tname = "Octo Cat"\n\temail = "1+octo@users.noreply.github.com"\n')
    github_access.apply(True)
    config = container["gitconfig"]

    def identity(origin: str | None, local_name: str | None = None) -> str:
        folder = box.make_repo(origin)
        if local_name:
            subprocess.run(["git", "-C", str(folder), "config", "user.name", local_name], check=True, env=box.env())
        out = _git(["config", "--get", "user.name"], config=config, cwd=folder, home=box.home)
        return out.stdout.strip()

    for origin in (
        "https://github.com/acme/specs.git",
        "git@github.com:acme/specs.git",
        "ssh://git@github.com/acme/specs.git",
    ):
        subprocess.run(["rm", "-rf", str(box.tmp / "repo")], check=True)
        assert identity(origin) == "Octo Cat", origin
    subprocess.run(["rm", "-rf", str(box.tmp / "repo")], check=True)
    assert identity("https://gitlab.com/acme/specs.git") == ""
    subprocess.run(["rm", "-rf", str(box.tmp / "repo")], check=True)
    assert identity("https://github.com/acme/specs.git", local_name="Local Name") == "Local Name"


def test_git_itself_asks_the_helper_for_the_token_with_the_path(
    box: Box, container: dict[str, Path]
) -> None:
    """``git credential fill`` against the generated section: github.com runs the
    helper with the path (``useHttpPath``); another host does not."""
    github_access.apply(True)
    config = container["gitconfig"]
    git_env = {
        **box.env(), "GIT_CONFIG_SYSTEM": str(config), "GIT_CONFIG_NOSYSTEM": "",
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
    }
    git_env.pop("GIT_CONFIG_NOSYSTEM")

    out = subprocess.run(
        ["git", "credential", "fill"],
        input="protocol=https\nhost=github.com\npath=acme/specs.git\n\n",
        capture_output=True, text=True, timeout=60, cwd=box.cwd, check=False, env=git_env,
    )
    assert f"password={TOKEN}" in out.stdout and "username=x-access-token" in out.stdout, out.stderr
    assert box.backend.asked == [{"repo": "acme/specs", "op": "read"}]

    other = subprocess.run(
        ["git", "credential", "fill"],
        input="protocol=https\nhost=gitlab.com\npath=acme/specs.git\n\n",
        capture_output=True, text=True, timeout=60, cwd=box.cwd, check=False, env=git_env,
    )
    assert other.returncode != 0 and TOKEN not in other.stdout
    assert len(box.backend.requests) == 1


# ── 8. Mode bits and shebangs ───────────────────────────────────────────────


@pytest.mark.parametrize("script", [GH, HELPER], ids=["gh", "git-credential-cinna"])
def test_the_scripts_are_executable_python_run_in_isolated_mode(script: Path) -> None:
    mode = script.stat().st_mode
    assert stat.S_IMODE(mode) == 0o755, oct(mode)
    assert os.access(script, os.X_OK)
    assert script.read_text().splitlines()[0] == "#!/usr/bin/env -S python3 -I"
