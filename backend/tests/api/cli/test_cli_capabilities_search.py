"""CLI capability search (docs/plans/capability_discovery_p2_plan.md §3, §12 T6).

``POST /cli/agents/{agent_id}/capabilities/search`` with an agent-scoped CLI
token: the rows of ``GET /capabilities/search`` with ``installed_state`` set
for the token's agent. The account api-proxy reachability of
``GET /capabilities/search`` is asserted in
``tests/unit/test_api_proxy_policy.py::TestDefaultAllow``.
"""
import uuid

from fastapi.testclient import TestClient

from app.core.config import settings
from tests.utils.agent import create_agent_via_api
from tests.utils.background_tasks import drain_tasks
from tests.utils.capabilities import (
    plugin_files,
    plugin_marketplace,
    set_agent_proposals,
)
from tests.utils.cli import cli_auth_headers, create_setup_token, exchange_setup_token
from tests.utils.knowledge_article import patched_query_embedding
from tests.utils.llm_plugin import (
    discover_plugins,
    install_agent_plugin,
    plugins_by_name,
)

_BASE = f"{settings.API_V1_STR}/cli"


def _tok() -> str:
    return "zq" + "".join(c for c in uuid.uuid4().hex if c.isalpha())[:5] + "x"


def test_cli_capability_search_reports_installed_state_for_the_token_agent(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. Two plugins; one installed on the CLI token's agent.
    2. Search -> 200, ``installed_state`` per row, ``policy`` and ``warnings``.
    3. ``kinds`` and ``limit`` apply; the proposal switch does not filter it.
    4. Another agent's id -> 403; bad body -> 422; a user token -> 401.
    """
    h = superuser_token_headers
    t = _tok()
    installed, other = f"{t}-in", f"{t}-out"
    market = plugin_marketplace(
        client, h, {installed: {}, other: {}}, {**plugin_files(installed), **plugin_files(other)},
    )
    plugins = plugins_by_name(discover_plugins(client, h, marketplace_id=market["id"]))
    agent = create_agent_via_api(client, h)
    drain_tasks()
    install_agent_plugin(client, h, agent["id"], plugins[installed]["id"])
    exchange = exchange_setup_token(client, create_setup_token(client, h, agent["id"])["token"])
    cli_h = cli_auth_headers(exchange["cli_token"])
    url = f"{_BASE}/agents/{agent['id']}/capabilities/search"

    # ── Phase 1-2: installed state ────────────────────────────────────
    with patched_query_embedding() as embed:
        r = client.post(url, headers=cli_h, json={"q": t, "kinds": ["plugin"]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"data", "count", "policy", "warnings"}
    states = {row["name"]: (row["installed_state"], row["actions"]) for row in body["data"]}
    assert states == {installed: ("installed", []), other: ("not_installed", ["install"])}
    assert body["count"] == 2 and body["warnings"] == []
    assert embed.call_count == 0

    # ── Phase 3: limit; the switch does not filter a user search ──────
    set_agent_proposals(client, h, "off")
    r = client.post(url, headers=cli_h, json={"q": t, "kinds": ["plugin"], "limit": 1})
    assert r.status_code == 200 and r.json()["count"] == 1
    assert r.json()["policy"] == {"agent_proposals": "off"}

    # ── Phase 4: guards ───────────────────────────────────────────────
    stranger = create_agent_via_api(client, h)
    r = client.post(f"{_BASE}/agents/{stranger['id']}/capabilities/search", headers=cli_h, json={"q": t})
    assert r.status_code == 403
    for bad in ({}, {"q": ""}, {"q": t, "kinds": ["nope"]}, {"q": t, "limit": 51}):
        assert client.post(url, headers=cli_h, json=bad).status_code == 422, bad
    assert client.post(url, headers=h, json={"q": t}).status_code == 401
