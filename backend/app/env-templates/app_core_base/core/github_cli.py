"""
``gh`` and git's credential helper, as this agent's commands see them.

``bin/gh`` (linked as ``/usr/local/bin/gh``) and ``bin/git-credential-cinna`` run
this. Both ask the backend for the owner's GitHub token for one repository, and
run the real ``gh`` with it or hand it to git. A refusal is a sentence for a
person, printed as it came. The agent can go around all of this: whether a token
goes out is the backend's decision.

The user's own login wins: with ``GH_TOKEN``, ``GITHUB_TOKEN`` or a ``gh`` login
in the container, the real ``gh`` runs as it is.

The token goes only into the environment of the ``gh`` that is run and to git on
stdout; never on a command line, in a file or in a log.

Which repository a command names, and which commands write, follow Cinna
Desktop's wrapper (``ghShim.ts``). Stdlib only.
"""

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from http.client import HTTPException
from typing import NoReturn

from agent_token import current_agent_token

BUNDLED_GH = "/usr/local/lib/cinna/gh"  # Also in server/github_access.py.
TOKEN_PATH = "/api/v1/agent/github/token"
TIMEOUT_SECONDS = 25

EXIT_REFUSED = 4  # gh's own "authentication required"
EXIT_FAILED = 1

TRY_AGAIN = "Cinna could not answer for GitHub just now. Try again in a moment."
SIGNED_IN_BY_CINNA = "Cinna signs in to GitHub for this agent."

# Fixed, so nothing piles up; the variable is for tests.
CONFIG_DIR = os.environ.get("CINNA_GH_CONFIG_DIR") or "/run/cinna/gh-config"
_WRAPPER = os.path.join(os.path.dirname(os.path.realpath(__file__)), "bin", "gh")


class Refused(Exception):
    def __init__(self, message: str, exit_code: int) -> None:
        super().__init__(message)
        self.exit_code = exit_code


# ── The backend ─────────────────────────────────────────────────────────────


def _say(message: object) -> None:
    sys.stderr.write(f"{message}\n")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The environment's token goes to the backend and nowhere else."""

    def redirect_request(self, *args, **kwargs):
        return None


def ask_for_token(repo: str | None, op: str) -> str:
    """The owner's token for ``repo`` (``owner/name``). Raises :class:`Refused`."""
    backend = os.environ.get("BACKEND_URL", "").rstrip("/")
    env_id = os.environ.get("ENV_ID", "")
    env_token = current_agent_token()
    if not (backend and env_id and env_token):
        raise Refused(TRY_AGAIN, EXIT_FAILED)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect()
    )
    try:
        request = urllib.request.Request(
            backend + TOKEN_PATH,
            data=json.dumps({"repo": repo, "op": op}).encode(),
            headers={
                "Authorization": f"Bearer {env_token}",
                "X-Agent-Env-Id": env_id,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            token = json.load(response)["token"]
    except urllib.error.HTTPError as exc:
        raise _refusal(exc) from None
    except (OSError, HTTPException, ValueError, KeyError, TypeError):
        raise Refused(TRY_AGAIN, EXIT_FAILED) from None
    if not isinstance(token, str) or not token or not token.isprintable():
        raise Refused(TRY_AGAIN, EXIT_FAILED)
    return token


def _refusal(error: urllib.error.HTTPError) -> Refused:
    """What a refusal says. An env-auth error has no ``{code, message}``."""
    try:
        message = json.load(error)["detail"]["message"]
    except (OSError, HTTPException, ValueError, KeyError, TypeError):
        message = None
    if not isinstance(message, str) or not message:
        return Refused(TRY_AGAIN, EXIT_FAILED)
    return Refused(message, EXIT_REFUSED if error.code in (403, 409) else EXIT_FAILED)


# ── Which repository ────────────────────────────────────────────────────────

_GITHUB_PREFIXES = (
    "https://github.com/",
    "github.com/",
    "git@github.com:",
    "ssh://git@github.com/",
)
_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")

# gh commands on the current folder's repository, when they name none.
_REPO_COMMANDS = {
    *("pr", "issue", "release", "run", "workflow", "browse", "cache", "secret"),
    *("variable", "label", "ruleset", "attestation"),
}
# `gh repo <sub> [<repository>]`.
_REPO_SUBCOMMANDS = {
    *("clone", "view", "edit", "fork", "sync", "set-default"),
    *("archive", "unarchive", "delete"),
}
# Flags of those that take a value, so it isn't read as the repository.
_VALUE_FLAGS = frozenset(
    "-u --upstream-remote-name --fork-name --remote-name --org -s --source --state "
    "-b --branch --body -B --base -H --head -t --title --template -F --body-file "
    "-l --label -a --assignee -r --reviewer -m --milestone -q --jq --json -L --limit "
    "-S --search -d --description -h --homepage --default-branch --add-topic "
    "--remove-topic --visibility".split()
)


def _without(value: str, suffix: str) -> str:
    return value[: -len(suffix)] if value.endswith(suffix) else value


def repo_of(value: str) -> str | None:
    """``owner/repo`` from a name, ``github.com/OWNER/REPO``, a URL or a remote."""
    for prefix in _GITHUB_PREFIXES:
        if value.startswith(prefix):
            value = value[len(prefix) :]
            break
    else:
        if ":" in value or "@" in value:
            return None
    value = _without(_without(value, "/"), ".git")
    return value if _REPO_RE.fullmatch(value) else None


def _is_foreign(value: str) -> bool:
    """Whether a repository is on a host other than github.com."""
    if value.startswith((*_GITHUB_PREFIXES, "http://github.com/")):
        return False
    value = value.rstrip("/")
    return "://" in value or bool(re.match(r"[^/]*@[^/]*:", value)) or (
        value.count("/") >= 2
    )


def repo_flag(args: list[str]) -> str | None:
    """The value of ``-R``/``--repo``, as written."""
    for index, arg in enumerate(args):
        if arg == "--":
            return None
        if arg in ("-R", "--repo"):
            return args[index + 1] if index + 1 < len(args) else ""
        if arg.startswith("--repo="):
            return arg[len("--repo=") :]
        if arg.startswith("-R"):
            return arg[2:].removeprefix("=")
    return None


def _repo_positional(args: list[str]) -> str | None:
    """The repository in ``gh repo <sub> … <repository>``, as written."""
    if args[:1] != ["repo"] or args[1:2] == [] or args[1] not in _REPO_SUBCOMMANDS:
        return None
    skip = False
    for arg in args[2:]:
        if skip:
            skip = False
        elif arg == "--":
            return None
        elif arg in _VALUE_FLAGS:
            skip = True
        elif not arg.startswith("-"):
            return arg
    return None


def named_repo(args: list[str]) -> str | None:
    """The repository a ``gh`` command is about, when it can be told."""
    flag = repo_flag(args)
    if flag is not None:
        return repo_of(flag)
    positional = _repo_positional(args)
    if positional is not None:
        return repo_of(positional)
    if args[:1] == ["api"]:
        for arg in args[1:]:
            path = arg.removeprefix("/")
            if path.startswith("repos/"):
                parts = re.split(r"[/?#]", path)
                return repo_of("/".join(parts[1:3])) if len(parts) > 2 else None
        return None
    command, sub = (*args, "", "")[:2]
    if command == "repo":
        about_folder = sub in (_REPO_SUBCOMMANDS - {"clone"}) | {"rename", "deploy-key"}
    else:
        about_folder = command in _REPO_COMMANDS
    return _origin() if about_folder else None


def _origin() -> str | None:
    """The current folder's origin, when it is on github.com."""
    try:
        completed = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    url = completed.stdout.strip()
    # A bare "owner/repo" is a local path here.
    return repo_of(url) if url.startswith(_GITHUB_PREFIXES) else None


# ── Reading or writing ──────────────────────────────────────────────────────

# Explicit and conservative: anything not here only reads, as far as is known.
_WRITES = {
    "pr": "create edit merge comment close reopen review ready lock unlock",
    "issue": "create edit comment close reopen delete lock unlock transfer pin unpin",
    "release": "create edit delete upload delete-asset",
    "repo": "edit delete archive unarchive rename fork sync",
    "label": "create edit delete clone",
    "secret": "set delete",
    "variable": "set delete",
    "workflow": "run enable disable",
    "run": "rerun cancel delete",
    "cache": "delete",
}
_API_FIELD_FLAGS = ("--field", "--raw-field", "--input")


def op_of(args: list[str]) -> str:
    """``write`` for a ``gh`` command known to change something on GitHub."""
    command, sub = (*args, "", "")[:2]
    if sub and sub in _WRITES.get(command, "").split():
        return "write"
    if [command, sub] == ["repo", "deploy-key"]:
        return "write" if args[2:3] in (["add"], ["delete"]) else "read"
    if command == "api" and _api_writes(args[1:]):
        return "write"
    return "read"


def _api_writes(args: list[str]) -> bool:
    previous = ""
    for arg in args:
        method = None
        if previous in ("-X", "--method"):
            method = arg
        elif arg.startswith("--method="):
            method = arg[len("--method=") :]
        elif arg.startswith("-X") and len(arg) > 2:
            method = arg[2:].removeprefix("=")
        if method is not None and method.upper() != "GET":
            return True
        if arg.startswith(("-f", "-F")) or arg.partition("=")[0] in _API_FIELD_FLAGS:
            return True
        previous = arg
    return False


# ── gh ──────────────────────────────────────────────────────────────────────


def run_gh(args: list[str]) -> int:
    """Run ``gh`` for the agent. Returns only when it isn't run."""
    if _has_own_login():
        return _exec_gh(_gh_on_path() or BUNDLED_GH, args, dict(os.environ))
    if args[:2] == ["auth", "git-credential"]:
        # A `gh auth setup-git` from before Cinna signed in.
        return run_git_credential(args[2:])
    if _is_other_host(args):
        return _exec_gh(_real_gh(), args, dict(os.environ))
    if _is_login_command(args):
        _say(SIGNED_IN_BY_CINNA)
        return EXIT_REFUSED
    if _needs_no_login(args):
        return _exec_gh(_real_gh(), args, dict(os.environ))
    try:
        token = ask_for_token(named_repo(args), op_of(args))
    except Refused as refused:
        _say(refused)
        return refused.exit_code
    return _exec_gh(_real_gh(), args, _environment_with(token))


def _has_own_login() -> bool:
    if os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"):
        return True
    config = os.environ.get("GH_CONFIG_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "gh"
    )
    try:
        with open(os.path.join(config, "hosts.yml"), encoding="utf-8") as hosts:
            # After `gh auth logout` the file is there, and empty.
            return "github.com" in hosts.read()
    except (OSError, ValueError):
        return False


def _is_other_host(args: list[str]) -> bool:
    hosts = [os.environ.get("GH_HOST")]
    for index, arg in enumerate(args):
        if arg == "--":
            break
        if arg == "--hostname":
            hosts += args[index + 1 : index + 2]
        elif arg.startswith("--hostname="):
            hosts.append(arg[len("--hostname=") :])
    if any(host and host.lower() != "github.com" for host in hosts):
        return True
    flag = repo_flag(args)
    named = flag if flag is not None else _repo_positional(args)
    return named is not None and _is_foreign(named)


def _is_login_command(args: list[str]) -> bool:
    if args[:1] != ["auth"]:
        return False
    if args[1:2] == ["status"]:
        return any(
            arg.startswith("--show-token") or re.fullmatch(r"-[a-z]*t[a-z]*", arg)
            for arg in args[2:]
        )
    return args[1:2] in (["login"], ["token"], ["refresh"], ["setup-git"])


def _needs_no_login(args: list[str]) -> bool:
    if not args or args[0] in ("--version", "version", "help", "completion"):
        return True
    return "--help" in args or "-h" in args


def _empty_config_dir() -> str:
    """A fixed, empty ``gh`` config folder: nothing accumulates, no token is
    written (gh only gets the token from its environment)."""
    path = CONFIG_DIR
    try:
        if os.path.islink(path) or (os.path.exists(path) and not os.path.isdir(path)):
            os.unlink(path)
        os.makedirs(path, mode=0o700, exist_ok=True)
        os.chmod(path, 0o700)
        for name in ("config.yml", "hosts.yml"):
            try:
                os.unlink(os.path.join(path, name))
            except FileNotFoundError:
                pass
    except OSError:
        pass  # gh then runs with whatever it finds; the token is still env-only
    return path


def _environment_with(token: str) -> dict[str, str]:
    env = dict(os.environ)
    for name in (
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
        "GH_HOST",
    ):
        env.pop(name, None)
    env["GH_TOKEN"] = token
    # Empty, so no login or setting left in the container mixes in.
    env["GH_CONFIG_DIR"] = _empty_config_dir()
    env["GH_PROMPT_DISABLED"] = "1"
    return env


def _gh_on_path() -> str | None:
    """The first ``gh`` on ``PATH`` that isn't this wrapper."""
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        found = os.path.join(directory, "gh")
        if (
            directory
            and os.path.isfile(found)
            and os.access(found, os.X_OK)
            and os.path.realpath(found) != _WRAPPER
        ):
            return found
    return None


def _real_gh() -> str:
    bundled = os.access(BUNDLED_GH, os.X_OK)
    return BUNDLED_GH if bundled else _gh_on_path() or BUNDLED_GH


def _exec_gh(gh: str, args: list[str], env: dict[str, str]) -> int:
    try:
        _exec(gh, args, env)
    except OSError:
        _say("gh: command not found")
        return 127


def _exec(gh: str, args: list[str], env: dict[str, str]) -> NoReturn:
    sys.stdout.flush()
    os.execve(gh, [gh, *args], env)


# ── git ─────────────────────────────────────────────────────────────────────


def run_git_credential(args: list[str]) -> int:
    """git's credential helper: ``get`` on stdin, the token on stdout.

    No answer (and exit 0) is how a helper says no; git then fails by itself.
    """
    if args[:1] != ["get"]:
        return 0  # A token Cinna gave is not git's to store or erase.
    asked = {}
    for line in sys.stdin:
        key, separator, value = line.rstrip("\n").partition("=")
        if not separator:
            break
        asked[key] = value
    if asked.get("protocol") != "https" or asked.get("host") != "github.com":
        return 0
    # "owner/repo.git", or "owner/repo.git/info/lfs".
    repo = repo_of("/".join(asked.get("path", "").split("/")[:2]))
    try:
        token = ask_for_token(repo, "write" if _is_pushing() else "read")
    except Refused as refused:
        if repo is not None:  # Nameless: the advice would be about gh's -R.
            _say(refused)
        return 0
    sys.stdout.write(f"username=x-access-token\npassword={token}\n")
    return 0


def _is_pushing() -> bool:
    """Whether a ``git push`` started this, as far as can be told: git itself
    doesn't say."""
    pid = os.getppid()
    for _ in range(12):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as file:
                argv = file.read().split(b"\0")
            with open(f"/proc/{pid}/stat", "rb") as file:
                # "pid (name) state ppid …"; the name may hold anything.
                pid = int(file.read().rpartition(b")")[2].split()[1])
        except (OSError, ValueError, IndexError):
            return False
        if os.path.basename(argv[0]).startswith(b"git") and b"push" in argv[1:]:
            return True
        if pid <= 1:
            return False
    return False
