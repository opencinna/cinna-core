"""`file` credentials and the per-agent total cap (10,485,760 decoded bytes) at install.

An install never fails for a per-slot reason: a `file` credential that would take the
target agent over the cap is not linked, and the slot falls back to a placeholder.

Scenarios:
  1. Skill install: a `file` slot matching an owned credential that would exceed
     the cap installs, the owned credential stays unlinked, the slot gets a
     placeholder (needs setup).
  2. Bundle install with `mode="use_existing"` over the cap: install succeeds,
     the credential that does not fit is replaced by a placeholder, the others link.

Attach/replace refusals (400 `file_credentials_total_too_large`) are covered in
tests/api/credentials/test_file_credential_total_cap.py.
"""
from fastapi.testclient import TestClient

from app.core.config import settings
from tests.utils.agent import create_agent_via_api
from tests.utils.bundle import (
    install_bundle,
    make_bundle_public,
    make_user_and_headers,
    publish_bundle,
)
from tests.utils.credential import get_agent_credentials, update_credential
from tests.utils.file_credential import (
    MAX_FILE_BYTES,
    attach_credential,
    create_file_credential,
)
from tests.utils.skill_catalog import (
    install_skill,
    make_agent_with_env,
    make_developer,
    publish_skill,
    write_skill_with_credentials,
)

API = settings.API_V1_STR


def _mib(i: int) -> bytes:
    return bytes([i % 251]) * MAX_FILE_BYTES


def test_skill_file_slot_over_the_total_cap_falls_back_to_a_placeholder(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    pub, pub_headers = make_developer(client, superuser_token_headers)
    pub_agent, pub_env = make_agent_with_env(client, pub_headers, "FileCap-Publisher")
    write_skill_with_credentials(
        pub_env, "file-cap-skill", [{"slot": "slot-file", "type": "file"}]
    )
    revision = publish_skill(client, pub_headers, pub_agent, "file-cap-skill", visibility="public")
    assert revision["required_credentials"][0]["provided_by"] == "user"

    b, b_headers = make_developer(client, superuser_token_headers)
    b_agent, _ = make_agent_with_env(client, b_headers, "FileCap-B")
    for i in range(10):
        held = create_file_credential(client, b_headers, content=_mib(i), filename=f"h{i}.bin")
        assert attach_credential(client, b_headers, b_agent, held["id"]).status_code == 200
    owned = create_file_credential(client, b_headers, content=b"one byte too many", filename="o.bin")
    update_credential(client, b_headers, owned["id"], service_uri="slot-file")

    result = install_skill(client, b_headers, b_agent, revision["package_id"])

    prov = result["credential_provisioning"][0]
    assert prov["outcome"] == "placeholder_created", prov
    assert prov["needs_setup"] is True
    assert prov["credential_id"] != owned["id"]
    linked = {c["id"]: c for c in get_agent_credentials(client, b_headers, b_agent)["data"]}
    assert owned["id"] not in linked
    assert linked[prov["credential_id"]]["is_placeholder"] is True


def test_bundle_install_use_existing_files_over_the_total_cap_fall_back_to_a_placeholder(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    su = superuser_token_headers
    names = [f"fcap-{i}" for i in range(11)]

    # ── Publisher: one agent with eleven file credentials ────────────
    publisher = create_agent_via_api(client, su, name="FileCap-Bundle-Publisher")
    for name in names:
        cred = create_file_credential(client, su, content=b"p", filename="p.bin", name=name)
        assert attach_credential(client, su, publisher["id"], cred["id"]).status_code == 200
    fresh = publish_bundle(client, su, publisher["id"])
    make_bundle_public(client, su, fresh["bundle_uuid"])

    # ── Installer owns eleven 1 MiB files with the same names ────────
    _, h = make_user_and_headers(client)
    owned_ids = []
    spec = {}
    for i, name in enumerate(names):
        cred = create_file_credential(client, h, content=_mib(i), filename=f"m{i}.bin", name=name)
        owned_ids.append(cred["id"])
        spec[name] = {"mode": "use_existing", "credential_id": cred["id"]}

    install = install_bundle(client, h, fresh["bundle_id"], request_body={"credentials": spec})

    linked = get_agent_credentials(client, h, install["id"])["data"]
    assert len(linked) == 11
    real = [c for c in linked if c["id"] in owned_ids]
    placeholders = [c for c in linked if c["is_placeholder"] is True]
    assert len(real) == 10, [c["id"] for c in linked]
    assert len(placeholders) == 1
    assert placeholders[0]["id"] not in owned_ids
