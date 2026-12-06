"""Addons policy flags on ``/admin/server-config`` and their face in the directory."""
from fastapi.testclient import TestClient

from app.core.config import settings

from tests.utils.addons import DIRECTORY_URL, get_directory
from tests.utils.server_config import SERVER_CONFIG_URL, get_server_config

FLAGS = {
    "addons_external_directories": "external_directories",
    "addons_custom_mcp": "custom_mcp",
    "addons_plugin_hooks": "plugin_hooks",
    "addons_stdio_mcp": "stdio_mcp",
}


def test_addons_policy_flags_default_true_update_and_reach_directory(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    normal_user_token_headers: dict[str, str],
) -> None:
    """
    1. All four default to true, in the config and in the directory ``policy``.
    2. A superuser update persists, shows in the directory policy and changes the ETag.
    3. A partial update leaves the other flags alone.
    4. A normal user gets 403 on both verbs.
    """
    h, u = superuser_token_headers, normal_user_token_headers
    cfg = get_server_config(client, h)
    assert all(cfg[f] is True for f in FLAGS)
    before = get_directory(client, u)
    assert all(before["policy"][p] is True for p in FLAGS.values())

    r = client.put(
        SERVER_CONFIG_URL,
        headers=h,
        json={"addons_plugin_hooks": False, "addons_stdio_mcp": False},
    )
    assert r.status_code == 200, r.text
    assert r.json()["addons_plugin_hooks"] is False
    cfg = get_server_config(client, h)
    assert (cfg["addons_plugin_hooks"], cfg["addons_stdio_mcp"]) == (False, False)
    assert (cfg["addons_external_directories"], cfg["addons_custom_mcp"]) == (True, True)

    after = get_directory(client, u)
    assert after["policy"] == {
        "external_directories": True,
        "custom_mcp": True,
        "plugin_hooks": False,
        "stdio_mcp": False,
        "agent_proposals": "auto_allowed",
    }
    assert after["etag"] != before["etag"]
    conditional = client.get(DIRECTORY_URL, headers={**u, "If-None-Match": before["etag"]})
    assert conditional.status_code == 200, "the old ETag no longer matches"

    r = client.put(SERVER_CONFIG_URL, headers=h, json={"addons_custom_mcp": False})
    assert r.status_code == 200
    assert get_directory(client, u)["policy"]["custom_mcp"] is False
    assert get_server_config(client, h)["addons_plugin_hooks"] is False

    assert client.get(SERVER_CONFIG_URL, headers=u).status_code == 403
    assert client.put(SERVER_CONFIG_URL, headers=u, json={"addons_custom_mcp": True}).status_code == 403


def test_agent_proposals_defaults_to_auto_allowed_updates_and_reaches_directory_and_search(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    normal_user_token_headers: dict[str, str],
) -> None:
    """
    Capability discovery §6 (``addons_agent_proposals``):
      1. Default ``auto_allowed`` in the config, the directory policy and the
         capability search policy.
      2. Each of ``propose`` / ``off`` persists, changes the directory ETag and
         shows in both policies; the four flags are untouched.
      3. An unknown value is 422 and changes nothing; a normal user gets 403.
    """
    h, u = superuser_token_headers, normal_user_token_headers
    search_url = f"{settings.API_V1_STR}/capabilities/search"
    assert get_server_config(client, h)["addons_agent_proposals"] == "auto_allowed"
    before = get_directory(client, u)
    assert before["policy"]["agent_proposals"] == "auto_allowed"
    search = client.get(search_url, headers=u, params={"q": "anything"})
    assert search.status_code == 200 and search.json()["policy"] == {"agent_proposals": "auto_allowed"}

    etags = {before["etag"]}
    for value in ("propose", "off"):
        r = client.put(SERVER_CONFIG_URL, headers=h, json={"addons_agent_proposals": value})
        assert r.status_code == 200, r.text
        assert r.json()["addons_agent_proposals"] == value
        cfg = get_server_config(client, h)
        assert cfg["addons_agent_proposals"] == value
        assert all(cfg[f] is True for f in FLAGS)
        directory = get_directory(client, u)
        assert directory["policy"]["agent_proposals"] == value
        assert directory["etag"] not in etags, "the policy change must move the ETag"
        etags.add(directory["etag"])
        assert client.get(search_url, headers=u, params={"q": "x"}).json()["policy"] == {"agent_proposals": value}

    r = client.put(SERVER_CONFIG_URL, headers=h, json={"addons_agent_proposals": "sometimes"})
    assert r.status_code == 422, r.text
    assert get_server_config(client, h)["addons_agent_proposals"] == "off"
    r = client.put(SERVER_CONFIG_URL, headers=u, json={"addons_agent_proposals": "auto_allowed"})
    assert r.status_code == 403
