"""The "Finish setup" checklist of an agent's plugins, through its API.

``tests/api/agents/marketplace_skills/plugin_needs_cloud_test.py`` and the
bundle scenarios use these. Every answer is checked: not to be stored.
"""
import json
import uuid

import httpx
from fastapi.testclient import TestClient

from app.core.config import settings
from tests.utils.llm_plugin import (
    claude_repo,
    create_marketplace,
    discover_plugins,
    plugins_by_name,
    stubbed_plugin_fetch,
    sync_marketplace,
)

SPECS = "https://github.com/acme/specs"
SHOP = "https://github.com/acme/shop"
DOCS = "https://gitlab.example.com/acme/docs"

#: A repository the plugin sets itself, and writes to.
FIXED_SPECS = {"role": "specs", "url": SPECS, "access": "write", "description": "Specs"}
#: One the user chooses, in an account the plugin suggests.
CHOSEN_SHOP = {"role": "shop", "url": None, "owner": "acme", "description": "The code"}
#: One that isn't on GitHub.
FIXED_DOCS = {"role": "docs", "url": DOCS}


#: What an owner is shown for ``FIXED_SPECS``, to agree to it at install.
CONFIRM_SPECS = {"role": "specs", "url": SPECS, "access": "write"}


def needs_manifest(
    *,
    repositories: list[dict] | None = None,
    credentials: list[dict] | None = None,
    mcp: list[dict] | None = None,
) -> dict:
    body: dict = {"schema": 1}
    if repositories is not None:
        body["repositories"] = repositories
    if credentials is not None:
        body["credentials"] = credentials
    if mcp is not None:
        body["mcp"] = mcp
    return body


def plugin_files(name: str, manifest: dict, mcp_servers: dict | None = None) -> dict:
    files = {
        f"plugins/{name}/commands/go.md": "# go\n",
        f"plugins/{name}/.cinna-plugin/plugin.json": json.dumps(manifest),
    }
    if mcp_servers:
        files[f"plugins/{name}/.mcp.json"] = json.dumps({"mcpServers": mcp_servers})
    return files


def local_entry(name: str) -> dict:
    return {"name": name, "description": f"{name} plugin", "source": f"./plugins/{name}"}


def sync_needs_plugin(
    client: TestClient,
    su: dict[str, str],
    name: str,
    manifest: dict,
    *,
    market: dict | None = None,
    commit: str = "c0ffee000001",
    mcp_servers: dict | None = None,
    entry: dict | None = None,
) -> tuple[dict, dict]:
    """Sync (or re-sync) a one-plugin marketplace; ``(marketplace, discover row)``.

    ``entry`` replaces the marketplace.json entry (say, with one that is unsupported).
    """
    if market is None:
        market = create_marketplace(
            client, su, url=f"https://github.com/example/needs-{uuid.uuid4().hex[:8]}.git"
        )
    with stubbed_plugin_fetch({}):
        sync_marketplace(
            client,
            su,
            market["id"],
            populate=claude_repo(
                [entry or local_entry(name)],
                plugin_files(name, manifest, mcp_servers),
                # Stable: a re-sync under another name would be a rename.
                name=f"needs-{market['id'][:8]}",
            ),
            commit_hash=commit,
        )
    payload = discover_plugins(client, su, search=name)
    return market, plugins_by_name(payload)[name]


def install(
    client: TestClient,
    headers: dict[str, str],
    agent_id: str,
    plugin_id: str,
    *,
    confirm: list[dict] | bool = False,
    expected_status: int = 200,
) -> dict:
    """Install; ``confirm`` is what the owner was shown (``True``: ``CONFIRM_SPECS``)."""
    shown = [CONFIRM_SPECS] if confirm is True else (confirm or [])
    r = client.post(
        f"{settings.API_V1_STR}/llm-plugins/agents/{agent_id}/plugins",
        headers=headers,
        json={"plugin_id": plugin_id, "confirm_repositories": shown},
    )
    assert r.status_code == expected_status, r.text
    return r.json()


def needs_url(agent_id: str, *tail: str) -> str:
    return "/".join([f"{settings.API_V1_STR}/agents/{agent_id}/plugin-needs", *tail])


def checked(r: httpx.Response) -> httpx.Response:
    assert r.headers.get("cache-control") == "no-store", (r.request.url, r.status_code)
    return r


def get_needs(client: TestClient, headers: dict[str, str], agent_id: str) -> dict:
    r = checked(client.get(needs_url(agent_id), headers=headers))
    assert r.status_code == 200, r.text
    return r.json()


def put_repository(
    client: TestClient,
    headers: dict[str, str],
    agent_id: str,
    link_id: str,
    role: str,
    url: str | None,
    access: str | None = "auto",
) -> httpx.Response:
    """PUT a choice; ``access="auto"`` sends what the checklist shows (else ``read``)."""
    body: dict = {"url": url}
    if url is not None and access == "auto":
        seen = client.get(needs_url(agent_id), headers=headers)
        rows = [
            repo
            for plugin in (seen.json()["plugins"] if seen.status_code == 200 else [])
            if plugin["link_id"] == link_id
            for repo in plugin["repositories"]
            if repo["role"] == role
        ]
        access = rows[0]["access"] if rows else "read"
    if access not in (None, "auto"):
        body["access"] = access
    return checked(
        client.put(
            needs_url(agent_id, link_id, "repositories", role),
            headers=headers,
            json=body,
        )
    )


def allow_again(client: TestClient, headers: dict[str, str], agent_id: str) -> httpx.Response:
    return checked(client.post(needs_url(agent_id, "allow-again"), headers=headers, json={}))


def statuses(payload: dict) -> dict[str, str]:
    """``{role: status}`` of every repository row, over all plugins."""
    return {
        repo["role"]: repo["status"]
        for plugin in payload["plugins"]
        for repo in plugin["repositories"]
    }


def only_plugin(payload: dict) -> dict:
    assert len(payload["plugins"]) == 1, payload
    return payload["plugins"][0]


def error(r: httpx.Response) -> tuple[int, str]:
    return r.status_code, r.json()["detail"]["code"]
