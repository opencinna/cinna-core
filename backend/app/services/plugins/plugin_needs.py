"""The repositories and MCP servers a plugin says it needs. Pure: no DB, no network.

Parses the ``repositories`` and ``mcp`` arrays of ``.cinna-plugin/plugin.json``.
A bad entry is dropped with a message; nothing here ever raises or fails the
plugin. No message echoes a url or a description, which may hold a secret.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from typing import Any
from urllib.parse import urlsplit

from pydantic import ValidationError

from app.models.plugins.llm_plugin import PluginMcpNeed
from app.services.agents.skill_manifest import _bounded

MAX_NEEDS = 10
MAX_NEED_DESCRIPTION = 300
MAX_REPO_URL = 300
MAX_MCP_URL = 2048
MAX_SERVER_NAME = 100
_PATH_CHARS = frozenset("/\\#?%")

ROLE_RE = re.compile(r"[a-z][a-z0-9_-]{0,39}")
OWNER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
REPO_URL_RE = re.compile(
    r"https://([A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)"
    r"/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)"
)

_SCHEME = "https://"
#: Characters that can start a variable, or that no plain url contains.
_MCP_URL_FORBIDDEN = frozenset('${}<>"\\?#')
_WHERE = "in .cinna-plugin/plugin.json"


def normalize_repo_url(value: str) -> tuple[str | None, str | None]:
    """``(url, problem)`` for a declared repository url; exactly one is None.

    Scheme and host are lowercased, trailing slashes and one ``.git`` removed;
    the owner and repository keep their case.
    """
    if len(value) > MAX_REPO_URL:
        return None, f"the url is longer than {MAX_REPO_URL} characters"
    if value[: len(_SCHEME)].lower() != _SCHEME:
        return None, "the url must start with https://"
    rest = value[len(_SCHEME) :]
    if "@" in rest.split("/", 1)[0]:
        return None, "the url must not contain a user name or password"
    rest = rest.rstrip("/")
    if rest.lower().endswith(".git"):
        rest = rest[: -len(".git")]
    match = REPO_URL_RE.fullmatch(_SCHEME + rest)
    if match is None or any(part in (".", "..") for part in match.group(2, 3)):
        return None, "the url must look like https://<host>/<owner>/<repo>"
    host, owner, repo = match.groups()
    return f"{_SCHEME}{host.lower()}/{owner}/{repo}", None


def _is_encodable(value: str) -> bool:
    """False for text with a lone surrogate, which no response can carry."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def is_server_name(value: Any) -> bool:
    """A usable MCP server name: text, printable, not blank, not endless.

    It goes into url paths, so nothing that changes a path: no ``/ \\ # ? %``,
    and not ``.`` or ``..``.
    """
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value) <= MAX_SERVER_NAME
        and _is_encodable(value)
        and value.isprintable()
        and not any(c in _PATH_CHARS for c in value)
        and value not in (".", "..")
    )


def _description(value: Any) -> tuple[str | None, str | None]:
    """``(description, problem)``; blank means absent."""
    if value is None:
        return None, None
    if not isinstance(value, str) or not _is_encodable(value):
        return None, "the description must be text"
    value = value.strip()
    if len(value) > MAX_NEED_DESCRIPTION:
        return None, f"the description is longer than {MAX_NEED_DESCRIPTION} characters"
    return value or None, None


def _repository(
    raw: Any, seen_roles: set[str]
) -> tuple[dict[str, Any] | None, str | None]:
    """``(entry, problem)`` for one repository entry; exactly one is None."""
    if not isinstance(raw, dict):
        return None, "it must be an object with a role and a url"
    role = raw.get("role")
    if not isinstance(role, str) or not ROLE_RE.fullmatch(role):
        return None, (
            "it needs a role of lower case letters, digits, '_' or '-', "
            "starting with a letter, at most 40 characters"
        )
    if role in seen_roles:
        return None, f"the role '{role}' is declared twice"
    if "url" not in raw:
        return None, "it needs a url (null when the user chooses the repository)"
    url, problem = raw["url"], None
    if url is not None:
        if not isinstance(url, str):
            return None, "the url must be text or null"
        url, problem = normalize_repo_url(url)
        if problem is not None:
            return None, problem
    owner = raw.get("owner")
    if owner is not None and (
        not isinstance(owner, str) or not OWNER_RE.fullmatch(owner)
    ):
        return None, "the owner must be an account name"
    access = raw.get("access")
    if access is None:
        access = "read"
    if access not in ("read", "write"):
        return None, "access must be read or write"
    description, problem = _description(raw.get("description"))
    if problem is not None:
        return None, problem
    return {
        "role": role,
        "url": url,
        "owner": owner if url is None else None,
        "access": access,
        "description": description,
    }, None


def parse_repositories(raw: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """``(entries, messages)`` of a present ``repositories`` value."""
    if not isinstance(raw, list):
        return [], [
            f"The repositories {_WHERE} were ignored: "
            "it must be a list of entries, each with a role and a url"
        ]
    entries: list[dict[str, Any]] = []
    messages: list[str] = []
    if len(raw) > MAX_NEEDS:
        messages.append(f"Only the first {MAX_NEEDS} repositories {_WHERE} are used")
    roles: set[str] = set()
    for n, item in enumerate(raw[:MAX_NEEDS], start=1):
        entry, problem = _repository(item, roles)
        if entry is None:
            messages.append(f"The repository entry {n} {_WHERE} was ignored: {problem}")
            continue
        roles.add(entry["role"])
        entries.append(entry)
        if entry["url"] is not None and item.get("owner") is not None:
            messages.append(
                f"The repository entry {n} {_WHERE} has both a url and an owner: "
                "the owner is ignored"
            )
    return entries, messages


def mcp_public_url(transport: str, config: dict[str, Any]) -> str | None:
    """The server's url when it is a literal https url that can hold no value.

    Anything that could carry a secret (user name, query, fragment, variable
    or its default) is None, never a stripped url.
    """
    url = config.get("url")
    if transport == "stdio" or not isinstance(url, str):
        return None
    url = url.strip()
    if len(url) > MAX_MCP_URL:
        return None
    # ``isprintable`` is also False for control characters and lone surrogates.
    if any(c in _MCP_URL_FORBIDDEN or c.isspace() or not c.isprintable() for c in url):
        return None
    try:
        parts = urlsplit(url)
        _ = parts.port  # raises on an invalid port
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.hostname or "@" in parts.netloc:
        return None
    return url


def parse_mcp_needs(
    raw: Any,
    servers: dict[str, dict[str, Any]],
    describe: Callable[[str, dict[str, Any]], dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """``(entries, messages)`` of a present ``mcp`` value.

    ``servers`` is every MCP server the plugin defines; ``describe`` reads the
    ``transport`` and ``auth`` off one definition.
    """
    if not isinstance(raw, list):
        return [], [
            f"The MCP servers {_WHERE} were ignored: "
            "it must be a list of entries, each with a server"
        ]
    entries: list[dict[str, Any]] = []
    messages: list[str] = []
    if len(raw) > MAX_NEEDS:
        messages.append(f"Only the first {MAX_NEEDS} MCP servers {_WHERE} are used")
    seen: set[str] = set()
    for n, item in enumerate(raw[:MAX_NEEDS], start=1):
        server = item.get("server") if isinstance(item, dict) else None
        description: str | None = None
        problem: str | None = None
        if not isinstance(item, dict):
            problem = "it must be an object with a server"
        elif not is_server_name(server):
            problem = "it needs a server name"
        elif server not in servers:
            problem = f"the plugin defines no MCP server named '{_bounded(server)}'"
        elif server in seen:
            problem = f"the server '{server}' is listed twice"
        else:
            description, problem = _description(item.get("description"))
        if problem is not None:
            messages.append(f"The MCP entry {n} {_WHERE} was ignored: {problem}")
            continue
        seen.add(server)
        described = describe(server, servers[server])
        entries.append(
            {
                "server": server,
                "description": description,
                "transport": described["transport"],
                "url": mcp_public_url(described["transport"], servers[server]),
                "auth": described["auth"],
                "headers": bool(
                    servers[server].get("headers")
                    or servers[server].get("headersHelper")
                ),
            }
        )
    return entries, messages


def clean_needs(raw: Any) -> dict[str, list[dict[str, Any]]] | None:
    """``{"repositories": [...], "mcp": [...]}`` of an already analysed plugin.

    ``raw`` is the ``components`` of a marketplace entry, the needs frozen on an
    installed plugin, or those of a bundle's plugin, which a git repository may
    supply: entries that are not well formed are dropped, the lists bounded as
    the manifest's are. None: not known, which is what a Cinna manifest read
    before repositories or MCP headers were analysed is: it must not become a
    "needs nothing" that stays.
    """
    if not isinstance(raw, dict):
        return None
    raw_servers = raw.get("mcp")
    if raw.get("has_cinna_manifest") and (
        "repositories" not in raw
        or any(
            isinstance(item, dict) and "headers" not in item
            for item in (raw_servers if isinstance(raw_servers, list) else [])
        )
    ):
        return None
    repositories, _ = parse_repositories(raw.get("repositories") or [])
    servers: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_servers[:MAX_NEEDS] if isinstance(raw_servers, list) else []:
        try:
            need = PluginMcpNeed.model_validate(item)
        except ValidationError:
            continue
        if not is_server_name(need.server) or need.server in seen:
            continue
        seen.add(need.server)
        need.description, _ = _description(need.description)
        need.url = mcp_public_url(need.transport, {"url": need.url})
        servers.append(need.model_dump(mode="json"))
    return {"repositories": repositories, "mcp": servers}


def confirmed_bindings(
    needs: dict[str, list[dict[str, Any]]] | None,
    shown: Iterable[Any],
) -> dict[str, dict[str, str]]:
    """The bindings for what the owner was shown and agreed to.

    ``shown`` has ``role``, ``url`` and ``access``. Only a repository the plugin
    sets itself is bound, and only on an exact match of all three.
    """
    declared = {
        need["role"]: need
        for need in (needs or {}).get("repositories", [])
        if need["url"] is not None
    }
    found: dict[str, dict[str, str]] = {}
    for item in shown:
        need = declared.get(item.role)
        if need is None or item.access != need["access"]:
            continue
        url, _ = normalize_repo_url(item.url.strip())
        if url is not None and url.lower() == need["url"].lower():
            found[need["role"]] = {"url": need["url"], "access": need["access"]}
    return found
