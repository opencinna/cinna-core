"""
``file`` credential — env sync payload (pattern: test_ssh_key_credential_env_sync.py).

Covers:
  a) `secret_files` = [{credential_id, filename, content_base64}] carries the bytes
  b) the `credentials.json` entry has only the allowed fields, `file_path`
     `credentials/files/<id>/<filename>`, and no content
  c) the README names filename/sha256 and never the content
  d) a filename-only edit keeps the content in `secret_files`
  e) an empty draft gets no secret file and `credential_data == {}`
  f) unlinking empties `secret_files`
"""
import base64

from fastapi.testclient import TestClient

from tests.stubs.environment_adapter_stub import EnvironmentTestAdapter
from tests.utils.agent import create_agent_via_api, get_agent
from tests.utils.background_tasks import drain_tasks
from tests.utils.credential import (
    link_credential_to_agent,
    real_credentials_json,
    unlink_credential_from_agent,
)
from tests.utils.file_credential import (
    create_file_credential,
    post_file_credential,
    put_credential,
    sha256_hex,
)


def _agent_with_adapter(client, headers, patch_environment_adapter):
    agent = create_agent_via_api(client, headers)
    drain_tasks()
    agent = get_agent(client, headers, agent["id"])
    assert agent["active_environment_id"] is not None
    adapter = EnvironmentTestAdapter()
    patch_environment_adapter.get_adapter = lambda env: adapter
    return agent, adapter


def test_file_credential_env_sync_payload_shape_and_no_content_in_json(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    1. Link a file credential → secret_files carries id, filename and the bytes
    2. credentials_json entry: allowed fields only, file_path, no content
    3. README: filename and sha256, no content
    4. A filename-only edit re-syncs with the same bytes under the new name
    5. An empty draft gets no secret file and credential_data == {}
    6. Unlinking empties secret_files
    """
    h = superuser_token_headers
    content = b"PRIVATE-FILE-BODY-9f3c\n\x00\x01binary"
    cred = create_file_credential(
        client, h, content=content, filename="svc.key", mime_type="application/octet-stream"
    )
    cid = cred["id"]
    agent, adapter = _agent_with_adapter(client, h, patch_environment_adapter)

    # ── Phase 1: link → secret_files ─────────────────────────────────
    link_credential_to_agent(client, h, agent["id"], cid)
    env_data = adapter.credentials_set
    assert env_data
    files = env_data["secret_files"]
    assert files == [
        {
            "credential_id": cid,
            "filename": "svc.key",
            "content_base64": base64.b64encode(content).decode("ascii"),
        }
    ]

    # ── Phase 2: credentials.json entry ──────────────────────────────
    entries = real_credentials_json(env_data)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["id"] == cid
    assert entry["type"] == "file"
    assert entry["credential_data"] == {
        "filename": "svc.key",
        "mime_type": "application/octet-stream",
        "size": len(content),
        "sha256": sha256_hex(content),
        "file_path": f"credentials/files/{cid}/svc.key",
    }
    assert "content_base64" not in str(entries)
    assert "PRIVATE-FILE-BODY" not in str(entries)

    # ── Phase 3: README ──────────────────────────────────────────────
    readme = env_data["credentials_readme"]
    assert "svc.key" in readme
    assert sha256_hex(content) in readme
    assert base64.b64encode(content).decode("ascii") not in readme
    assert "PRIVATE-FILE-BODY" not in readme

    # ── Phase 4: filename-only edit keeps the content ────────────────
    r = put_credential(client, h, cid, credential_data={"filename": "renamed.key"})
    assert r.status_code == 200, r.text
    files = adapter.credentials_set["secret_files"]
    assert [f["filename"] for f in files] == ["renamed.key"]
    assert base64.b64decode(files[0]["content_base64"]) == content
    entry = real_credentials_json(adapter.credentials_set)[0]
    assert entry["credential_data"]["file_path"] == f"credentials/files/{cid}/renamed.key"
    assert entry["credential_data"]["sha256"] == sha256_hex(content)

    # ── Phase 5: empty draft ─────────────────────────────────────────
    draft = post_file_credential(client, h, {}).json()
    link_credential_to_agent(client, h, agent["id"], draft["id"])
    assert [f["credential_id"] for f in adapter.credentials_set["secret_files"]] == [cid]
    draft_entry = next(
        e for e in real_credentials_json(adapter.credentials_set) if e["id"] == draft["id"]
    )
    assert draft_entry["credential_data"] == {}

    # ── Phase 6: unlink → empty ──────────────────────────────────────
    unlink_credential_from_agent(client, h, agent["id"], cid)
    unlink_credential_from_agent(client, h, agent["id"], draft["id"])
    assert adapter.credentials_set["secret_files"] == []
