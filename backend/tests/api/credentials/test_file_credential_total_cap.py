"""
``file`` credentials — per-agent total cap (10,485,760 decoded bytes).

Covers (API only; 1 MiB fixtures, ten of them are exactly the cap):
  1. Attach: ten 1 MiB files fit, the eleventh is a 400 with a
     `{code, message}` detail and no link; idempotent re-attach, non-file
     credentials and a second agent are unaffected; the CLI
     `share-with-agent` path enforces the same rule.
  2. Replace: a growing replace on a credential linked to an agent at the
     cap is a 400 (nothing written, link kept); equal or smaller is a 200.
  3. `setup-credentials` (install placeholder upload) over the cap is a 400.
"""
from fastapi.testclient import TestClient

from app.core.config import settings
from tests.utils.agent import create_agent_via_api
from tests.utils.bundle import install_bundle, make_user_and_headers
from tests.utils.cli import (
    account_cli_headers,
    account_share_credential_with_agent,
    bootstrap_account_token,
)
from tests.utils.credential import (
    create_random_credential,
    get_agent_credentials,
    link_credential_to_agent,
)
from tests.utils.file_credential import (
    MAX_FILE_BYTES,
    attach_credential,
    create_file_credential,
    file_data,
    file_placeholder_of,
    get_file_with_data,
    publish_public_bundle_with_file_credential,
    put_credential,
    sha256_hex,
)

API = settings.API_V1_STR
CODE = "file_credentials_total_too_large"


def _mib(i: int) -> bytes:
    """1 MiB of distinct content per index."""
    return bytes([i % 251]) * MAX_FILE_BYTES


def _fill_to_cap(client, headers, agent_id, *, first: int = 0, count: int = 10) -> list[str]:
    ids = []
    for i in range(first, first + count):
        cred = create_file_credential(client, headers, content=_mib(i), filename=f"f{i}.bin")
        r = attach_credential(client, headers, agent_id, cred["id"])
        assert r.status_code == 200, (i, r.text)
        ids.append(cred["id"])
    return ids


def _linked_ids(client, headers, agent_id) -> set[str]:
    return {c["id"] for c in get_agent_credentials(client, headers, agent_id)["data"]}


def test_attach_over_the_total_cap_is_refused_on_every_attach_path(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. Ten 1 MiB files attach; the eleventh (1 byte) is a 400 naming the agent and 10 MB
    2. The refused link is absent afterwards
    3. Re-attaching a linked credential at the cap is a 200 (idempotent)
    4. A non-file credential attaches freely at the cap
    5. CLI share-with-agent is refused with the same code
    6. A second agent accepts the same credential
    """
    h = superuser_token_headers
    agent = create_agent_via_api(client, h, name="Cap-Agent")
    other = create_agent_via_api(client, h, name="Cap-Other-Agent")

    # ── Phase 1: fill to exactly the cap ─────────────────────────────
    ids = _fill_to_cap(client, h, agent["id"])

    # ── Phase 2: one byte more is refused ────────────────────────────
    extra = create_file_credential(client, h, content=b"x", filename="extra.bin")
    r = attach_credential(client, h, agent["id"], extra["id"])
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert detail["code"] == CODE
    assert 'agent "Cap-Agent"' in detail["message"]
    assert "10 MB" in detail["message"]
    assert extra["id"] not in _linked_ids(client, h, agent["id"])

    # ── Phase 3: idempotent re-attach ────────────────────────────────
    r = attach_credential(client, h, agent["id"], ids[0])
    assert r.status_code == 200, r.text
    assert len(_linked_ids(client, h, agent["id"])) == 10

    # ── Phase 4: non-file credentials are not counted ────────────────
    tok = create_random_credential(client, h, credential_type="api_token")
    link_credential_to_agent(client, h, agent["id"], tok["id"])

    # ── Phase 5: CLI share-with-agent ────────────────────────────────
    jwt, _ = bootstrap_account_token(client, h)
    ah = account_cli_headers(jwt)
    r = client.post(
        f"{API}/cli/account/credentials/{extra['id']}/share-with-agent",
        headers=ah,
        json={"agent_id": agent["id"]},
    )
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["code"] == CODE
    assert extra["id"] not in _linked_ids(client, h, agent["id"])

    # ── Phase 6: a second agent accepts it (CLI and web paths) ───────
    account_share_credential_with_agent(client, ah, extra["id"], other["id"])
    assert extra["id"] in _linked_ids(client, h, other["id"])
    r = attach_credential(client, h, other["id"], ids[0])
    assert r.status_code == 200, r.text


def test_replace_that_grows_a_linked_file_over_the_cap_is_refused(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    Agent holds a small target file, nine 1 MiB files and a 1000-byte file.
      1. Growing the target to 1 MiB (over the cap) is a 400; sha unchanged, link kept
      2. An equal-size replace is a 200
      3. A smaller replace is a 200
      4. A metadata edit is never refused
    """
    h = superuser_token_headers
    agent = create_agent_via_api(client, h, name="Cap-Replace-Agent")
    target = create_file_credential(client, h, content=b"t" * 100, filename="target.bin")
    assert attach_credential(client, h, agent["id"], target["id"]).status_code == 200
    _fill_to_cap(client, h, agent["id"], first=1, count=9)
    small = create_file_credential(client, h, content=b"s" * 1000, filename="small.bin")
    assert attach_credential(client, h, agent["id"], small["id"]).status_code == 200
    before = get_file_with_data(client, h, target["id"])

    # ── Phase 1: growing replace refused ─────────────────────────────
    r = put_credential(client, h, target["id"], credential_data=file_data(_mib(99), "target.bin"))
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["code"] == CODE
    assert "1 linked agent" in r.json()["detail"]["message"]
    assert get_file_with_data(client, h, target["id"]) == before
    assert target["id"] in _linked_ids(client, h, agent["id"])

    # ── Phase 2: equal size ──────────────────────────────────────────
    r = put_credential(client, h, target["id"], credential_data=file_data(b"u" * 100, "target.bin"))
    assert r.status_code == 200, r.text
    assert get_file_with_data(client, h, target["id"])["sha256"] == sha256_hex(b"u" * 100)

    # ── Phase 3: smaller ─────────────────────────────────────────────
    r = put_credential(client, h, target["id"], credential_data=file_data(b"v" * 10, "target.bin"))
    assert r.status_code == 200, r.text
    assert get_file_with_data(client, h, target["id"])["size"] == 10

    # ── Phase 4: metadata edit ───────────────────────────────────────
    r = put_credential(client, h, target["id"], credential_data={"filename": "renamed.bin"})
    assert r.status_code == 200, r.text


def test_setup_credentials_upload_over_the_cap_is_refused(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """An install placeholder on an agent already at the cap cannot take even 1 byte."""
    su = superuser_token_headers
    fresh = publish_public_bundle_with_file_credential(client, su)
    _, h = make_user_and_headers(client)
    inst = install_bundle(client, h, fresh["bundle_id"])
    placeholder = file_placeholder_of(client, h, inst["id"])
    _fill_to_cap(client, h, inst["id"])

    url = f"{API}/agents/{inst['id']}/setup-credentials/{placeholder['id']}"
    r = client.put(url, headers=h, json={"credential_data": file_data(b"x")})
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["code"] == CODE
    got = client.get(f"{API}/credentials/{placeholder['id']}", headers=h).json()
    assert got["is_placeholder"] is True
