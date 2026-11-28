"""
``file`` (secret file) credential — create / validate / read / replace flows.

Covers (API only):
  1. Create, status, category, and what reads never carry (no content).
  2. Empty drafts are ``incomplete``.
  3. Per-file limits and the bare-string 422 codes.
  4. Server-computed size/sha256, client-sent values ignored.
  5. Metadata edit, replace, and name/notes-only edits.
  6. Bundle install placeholder (RP1): an upload flips ``is_placeholder``;
     oversized upload through ``setup-credentials`` is a 422.
"""
import base64

from fastapi.testclient import TestClient

from app.core.config import settings
from tests.utils.agent import get_agent
from tests.utils.bundle import install_bundle, make_user_and_headers
from tests.utils.credential import get_credential
from tests.utils.file_credential import (
    MAX_FILE_BYTES,
    create_file_credential,
    file_data,
    file_placeholder_of,
    get_file_with_data,
    post_file_credential,
    publish_public_bundle_with_file_credential,
    put_credential,
    sha256_hex,
)

API = settings.API_V1_STR


def test_file_credential_create_read_and_never_leaks_content(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. Create a complete file credential → type/status/category
    2. Public projection carries no credential_data
    3. with-data has filename/mime_type/size/sha256 and never content_base64
    4. It is listed under the owner's credentials
    """
    h = superuser_token_headers
    content = b"-----BEGIN KEY-----\nabc\n-----END KEY-----\n"

    # ── Phase 1: create ──────────────────────────────────────────────
    cred = create_file_credential(
        client, h, content=content, filename="key.pem", mime_type="application/x-pem-file"
    )
    cid = cred["id"]
    assert cred["type"] == "file"
    assert cred["status"] == "complete"
    assert cred["category"] == "mine"
    assert cred["is_placeholder"] is False
    assert "credential_data" not in cred
    assert "content_base64" not in str(cred)

    # ── Phase 2: public read ─────────────────────────────────────────
    got = get_credential(client, h, cid)
    assert got["status"] == "complete"
    assert got["category"] == "mine"
    assert "credential_data" not in got

    # ── Phase 3: with-data strips the content ────────────────────────
    r = client.get(f"{API}/credentials/{cid}/with-data", headers=h)
    assert r.status_code == 200, r.text
    assert "content_base64" not in r.text
    data = r.json()["credential_data"]
    assert data == {
        "filename": "key.pem",
        "mime_type": "application/x-pem-file",
        "size": len(content),
        "sha256": sha256_hex(content),
    }

    # ── Phase 4: listed ──────────────────────────────────────────────
    r = client.get(f"{API}/credentials/", headers=h)
    assert r.status_code == 200
    listed = {c["id"]: c for c in r.json()["data"]}
    assert listed[cid]["type"] == "file"
    assert listed[cid]["category"] == "mine"
    assert "content_base64" not in r.text

    # ── Phase 5: auth + ownership ────────────────────────────────────
    assert client.get(f"{API}/credentials/{cid}/with-data").status_code in (401, 403)
    _, other_h = make_user_and_headers(client)
    r = client.get(f"{API}/credentials/{cid}/with-data", headers=other_h)
    assert r.status_code in (400, 403, 404)
    assert "content_base64" not in r.text and "secret.txt" not in r.text


def test_file_credential_empty_draft_is_incomplete_and_can_be_filled(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. credential_data {} and null both create an incomplete draft
    2. A draft has no with-data content; a filename-only edit on it is a 422
    3. Uploading makes it complete
    """
    h = superuser_token_headers

    for draft in ({}, None):
        r = post_file_credential(client, h, draft)
        assert r.status_code == 200, r.text
        assert r.json()["type"] == "file"
        assert r.json()["status"] == "incomplete"
        assert r.json()["is_placeholder"] is False

    cid = r.json()["id"]
    r = put_credential(client, h, cid, credential_data={"filename": "x.txt"})
    assert r.status_code == 422
    assert r.json()["detail"] == "invalid_file_credential"
    assert get_credential(client, h, cid)["status"] == "incomplete"

    r = put_credential(client, h, cid, credential_data=file_data(b"now filled"))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "complete"
    assert get_file_with_data(client, h, cid)["size"] == len(b"now filled")


def test_empty_credential_data_on_update_keeps_content_and_empty_draft_stays_empty(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. {} and null credential_data on a filled credential: 200, content kept, complete
    2. {} on an empty draft: 200, still incomplete, data stays {}
    """
    h = superuser_token_headers
    cred = create_file_credential(client, h, content=b"keep me", filename="k.txt")
    before = get_file_with_data(client, h, cred["id"])

    for empty in ({}, None):
        r = put_credential(client, h, cred["id"], credential_data=empty)
        assert r.status_code == 200, (empty, r.text)
        assert r.json()["status"] == "complete"
        assert get_file_with_data(client, h, cred["id"]) == before

    draft = post_file_credential(client, h, {}).json()
    r = put_credential(client, h, draft["id"], credential_data={})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "incomplete"
    assert get_file_with_data(client, h, draft["id"]) == {}


def test_file_credential_size_boundary(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """Exactly 1 MiB is accepted (create and replace); one byte more is `file_too_large`."""
    h = superuser_token_headers
    exact = b"a" * MAX_FILE_BYTES
    over = b"a" * (MAX_FILE_BYTES + 1)

    cred = create_file_credential(client, h, content=exact, filename="big.bin")
    assert get_file_with_data(client, h, cred["id"])["size"] == MAX_FILE_BYTES

    r = post_file_credential(client, h, file_data(over, "big.bin"))
    assert r.status_code == 422
    assert r.json()["detail"] == "file_too_large"

    # Replace path
    small = create_file_credential(client, h, content=b"x")
    r = put_credential(client, h, small["id"], credential_data=file_data(over))
    assert r.status_code == 422
    assert r.json()["detail"] == "file_too_large"
    assert get_file_with_data(client, h, small["id"])["size"] == 1


def test_file_credential_rejects_bad_filenames_and_content(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """Per-file validation errors are 422 with a bare-string detail."""
    h = superuser_token_headers

    for bad in ("../x", ".", "..", "a/b", "a" * 129, "", "has space", "a\\b", "cert.pem\n"):
        r = post_file_credential(client, h, file_data(b"x", bad))
        assert r.status_code == 422, (bad, r.text)
        assert r.json()["detail"] == "invalid_filename", bad
    # Boundary: 128 chars is fine
    r = post_file_credential(client, h, file_data(b"x", "a" * 128))
    assert r.status_code == 200, r.text

    bad_b64 = {"filename": "a.txt", "content_base64": "!!! not base64 !!!"}
    r = post_file_credential(client, h, bad_b64)
    assert r.status_code == 422
    assert r.json()["detail"] == "invalid_file_content"

    zero = {"filename": "a.txt", "content_base64": ""}
    r = post_file_credential(client, h, zero)
    assert r.status_code == 422
    assert r.json()["detail"] == "invalid_file_content"
    r = post_file_credential(client, h, file_data(b"", "a.txt"))
    assert r.status_code == 422
    assert r.json()["detail"] == "invalid_file_content"

    # Same rules on replace
    cred = create_file_credential(client, h)
    r = put_credential(client, h, cred["id"], credential_data=file_data(b"x", "../x"))
    assert r.status_code == 422
    assert r.json()["detail"] == "invalid_filename"
    r = put_credential(
        client, h, cred["id"], credential_data=file_data(b"x", "cert.pem\n")
    )
    assert r.status_code == 422
    assert r.json()["detail"] == "invalid_filename"
    r = put_credential(client, h, cred["id"], credential_data=bad_b64)
    assert r.status_code == 422
    assert r.json()["detail"] == "invalid_file_content"
    assert get_file_with_data(client, h, cred["id"])["filename"] == "secret.txt"


def test_file_credential_ignores_client_size_sha_and_rejects_unknown_keys(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. Client-sent size/sha256 on create are dropped; the server's values win
    2. An unknown key on create or replace is a 422 invalid_file_credential
    3. A metadata edit may carry size/sha256 (ignored); any other key is a 422
    """
    h = superuser_token_headers
    content = b"real bytes"

    r = post_file_credential(
        client, h, file_data(content, size=999, sha256="0" * 64)
    )
    assert r.status_code == 200, r.text
    cid = r.json()["id"]
    stored = get_file_with_data(client, h, cid)
    assert stored["size"] == len(content)
    assert stored["sha256"] == sha256_hex(content)

    r = put_credential(
        client, h, cid,
        credential_data={"filename": "renamed.txt", "size": 1, "sha256": "f" * 64},
    )
    assert r.status_code == 200, r.text
    stored = get_file_with_data(client, h, cid)
    assert stored["filename"] == "renamed.txt"
    assert stored["size"] == len(content)
    assert stored["sha256"] == sha256_hex(content)

    r = put_credential(client, h, cid, credential_data={"filename": "x.txt", "surprise": 1})
    assert r.status_code == 422
    assert r.json()["detail"] == "invalid_file_credential"
    r = put_credential(client, h, cid, credential_data={"content": "nope"})
    assert r.status_code == 422
    assert get_file_with_data(client, h, cid)["filename"] == "renamed.txt"


def test_file_credential_replace_metadata_edit_and_name_only_edit(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. A name/notes-only PUT keeps everything
    2. A filename/mime_type edit keeps the content (same sha256, size)
    3. A replace recomputes size and sha256
    """
    h = superuser_token_headers
    v1 = b"version one"
    v2 = b"second version, longer"
    cred = create_file_credential(client, h, content=v1, filename="a.txt")
    cid = cred["id"]
    before = get_file_with_data(client, h, cid)

    # ── Phase 1: name/notes only ─────────────────────────────────────
    r = put_credential(client, h, cid, name="Renamed cred", notes="some notes")
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "Renamed cred"
    assert r.json()["status"] == "complete"
    assert get_file_with_data(client, h, cid) == before

    # ── Phase 2: metadata edit ───────────────────────────────────────
    r = put_credential(
        client, h, cid, credential_data={"filename": "b.txt", "mime_type": "text/plain"}
    )
    assert r.status_code == 200, r.text
    meta = get_file_with_data(client, h, cid)
    assert meta["filename"] == "b.txt"
    assert meta["mime_type"] == "text/plain"
    assert meta["size"] == len(v1)
    assert meta["sha256"] == sha256_hex(v1)

    # ── Phase 3: replace ─────────────────────────────────────────────
    r = put_credential(client, h, cid, credential_data=file_data(v2, "c.txt"))
    assert r.status_code == 200, r.text
    replaced = get_file_with_data(client, h, cid)
    assert replaced["filename"] == "c.txt"
    assert replaced["size"] == len(v2)
    assert replaced["sha256"] == sha256_hex(v2)
    assert replaced["sha256"] != before["sha256"]


def test_file_placeholder_from_install_is_completed_by_an_upload(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    RP1: a bundle install gives the installer an empty `file` placeholder.
      1. The placeholder is incomplete; the publisher's file is not delivered
      2. A filename-only edit on it is a 422 and it stays a placeholder
      3. An upload via PUT /credentials/{id} clears is_placeholder → complete
      4. A second installer completes theirs through setup-credentials;
         an oversized upload there is a 422 file_too_large
    """
    su = superuser_token_headers
    fresh = publish_public_bundle_with_file_credential(client, su)

    # ── Installer 1: PUT /credentials/{id} ───────────────────────────
    _, h1 = make_user_and_headers(client)
    inst1 = install_bundle(client, h1, fresh["bundle_id"])
    ph = file_placeholder_of(client, h1, inst1["id"])
    cid = ph["id"]
    cred = get_credential(client, h1, cid)
    assert cred["is_placeholder"] is True
    assert cred["status"] == "incomplete"
    assert get_file_with_data(client, h1, cid).get("size") in (None, 0)

    r = put_credential(client, h1, cid, credential_data={"filename": "x.txt"})
    assert r.status_code == 422
    assert r.json()["detail"] == "invalid_file_credential"
    assert get_credential(client, h1, cid)["is_placeholder"] is True

    r = put_credential(client, h1, cid, credential_data=file_data(b"my own file"))
    assert r.status_code == 200, r.text
    after = get_credential(client, h1, cid)
    assert after["is_placeholder"] is False
    assert after["status"] == "complete"

    # ── Installer 2: PUT /agents/{id}/setup-credentials/{cid} ────────
    _, h2 = make_user_and_headers(client)
    inst2 = install_bundle(client, h2, fresh["bundle_id"])
    cid2 = file_placeholder_of(client, h2, inst2["id"])["id"]
    url = f"{API}/agents/{inst2['id']}/setup-credentials/{cid2}"

    over = file_data(b"a" * (MAX_FILE_BYTES + 1))
    r = client.put(url, headers=h2, json={"credential_data": over})
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == "file_too_large"
    assert get_credential(client, h2, cid2)["is_placeholder"] is True

    r = client.put(url, headers=h2, json={"credential_data": file_data(b"installer two")})
    assert r.status_code == 200, r.text
    done = get_credential(client, h2, cid2)
    assert done["is_placeholder"] is False
    assert done["status"] == "complete"
    stored = get_file_with_data(client, h2, cid2)
    assert stored["sha256"] == sha256_hex(b"installer two")
    assert base64.b64decode(base64.b64encode(b"x")) == b"x"  # sanity: helper encoding is standard
    assert get_agent(client, h2, inst2["id"])["id"] == inst2["id"]
