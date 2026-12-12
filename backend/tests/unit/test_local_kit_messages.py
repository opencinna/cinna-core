"""Local Agent Kit message tool (contract 1.42.0, drafts 1.44.0) - pure unit tests.

`protocols/messages.schema.json` is what Cinna Desktop builds `messages_send`
from, and since 1.44.0 what cloud agents serve it from: there a call prepares a
draft for the owner to approve and returns `pending` (`x-hosts`).

Reads `$LOCAL_AGENT_KIT_DIR`, the repo checkout, then the synced snapshot
(`docs/` is not mounted in the backend container).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app.services.cli.local_agent_kit_service import LocalAgentKitService
from app.services.environments.platform_protocol_files import PROTOCOL_FILES

SCHEMA_PATH = "protocols/messages.schema.json"

# The wording measured against real models (desktop lane `messages_send`, 2026-12-11).
# Changing a word means measuring it again.
TOOL_DESCRIPTION = (
    "Send a message with files to another person, by name or email, when the user "
    "explicitly asks. The user approves each send. Covers send, share, forward, "
    "message or email to a colleague or teammate."
)

_BACKEND = Path(__file__).resolve().parents[2]
_SOURCE = _BACKEND.parent / "docs" / "local_agent_kit"
_SNAPSHOT = (
    _BACKEND / "app" / "env-templates" / "platform-knowledge-env"
    / "app" / "workspace" / "knowledge" / "local-kit"
)


def _find_kit_dir() -> Path:
    override = os.environ.get("LOCAL_AGENT_KIT_DIR")
    if override:
        return Path(override)
    return _SOURCE if (_SOURCE / "kit.json").is_file() else _SNAPSHOT


KIT_DIR = _find_kit_dir()


def _load(rel: str) -> dict:
    return json.loads((KIT_DIR / rel).read_text(encoding="utf-8"))


def _tool() -> dict:
    return _load(SCHEMA_PATH)["tools"]["messages_send"]


def _accepts(schema: dict, value: object) -> bool:
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema).is_valid(value)


def _call(**overrides: object) -> dict:
    call = {"to": "Anna", "title": "Q3 report", "summary": "Please finish it.", "body": "# Goal"}
    return {**call, **overrides}


def test_one_tool_with_the_measured_description() -> None:
    doc = _load(SCHEMA_PATH)
    assert doc["server"] == "cinna"
    assert doc["cinna_protocol"] == "messages/1"
    assert doc["protocol_version"] == 1
    # Agents never read the Inbox: no list or read tool.
    assert set(doc["tools"]) == {"messages_send"}
    assert doc["tools"]["messages_send"]["description"] == TOOL_DESCRIPTION


def test_the_input_accepts_a_message_and_refuses_one_over_its_limits() -> None:
    schema = _tool()["inputSchema"]
    for good in (
        _call(),
        _call(body=""),
        _call(title="t" * 200, summary="s" * 500, files=["a.md"] * 20),
    ):
        assert _accepts(schema, good), good
    for bad in (
        _call(title="t" * 201),
        _call(title=""),
        _call(summary="s" * 501),
        _call(summary=""),
        _call(to=""),
        _call(files=["a.md"] * 21),
        _call(files="a.md"),
        _call(extra=1),
    ):
        assert not _accepts(schema, bad), bad
    for field in ("to", "title", "summary", "body"):
        call = _call()
        del call[field]
        assert not _accepts(schema, call), field


def test_the_result_says_what_happened_in_a_sentence() -> None:
    schema = _tool()["result"]
    for status in ("sent", "declined", "failed", "pending"):
        assert _accepts(schema, {"status": status, "message": "Sent to Anna."})
        assert not _accepts(schema, {"status": status})
    assert _accepts(schema, {"status": "pending", "message": "Prepared.", "draft_id": "d-1"})
    assert not _accepts(schema, {"status": "queued", "message": "Waiting."})
    assert "draft_id" not in schema["required"]


def test_x_hosts_say_who_blocks_and_which_results_each_returns() -> None:
    doc = _load(SCHEMA_PATH)
    assert doc["x-hosts"] == {
        "desktop": {"blocking": True, "results": ["sent", "declined", "failed"]},
        "cloud": {"blocking": False, "results": ["pending", "failed"]},
        "cli": {"blocking": False, "results": ["pending", "failed"]},
    }
    enum = set(_tool()["result"]["properties"]["status"]["enum"])
    for host in doc["x-hosts"].values():
        assert set(host["results"]) <= enum
    # Additive only: desktop's registered tool still matches.
    assert "Cinna Desktop only" not in doc["description"]
    assert "Message id:" in doc["x-conditional-properties"]["reply_to"]["description"]


def test_reply_to_is_offered_only_conditionally() -> None:
    doc = _load(SCHEMA_PATH)
    base = doc["tools"]["messages_send"]["inputSchema"]
    assert not _accepts(base, _call(reply_to="m-1"))

    conditional = doc["x-conditional-properties"]["reply_to"]
    assert conditional["tool"] == "messages_send"
    assert "only in a chat where a message was opened" in conditional["description"]
    extended = {**base, "properties": {**base["properties"], "reply_to": conditional["schema"]}}
    assert _accepts(extended, _call(reply_to="m-1"))
    assert _accepts(extended, _call())


def test_the_kit_registers_and_publishes_the_schema() -> None:
    assert _load("kit.json")["protocols"]["messages"] == SCHEMA_PATH
    assert LocalAgentKitService._is_contract_member(SCHEMA_PATH)


def test_cloud_agents_receive_it() -> None:
    assert SCHEMA_PATH in PROTOCOL_FILES


def test_the_synced_snapshot_equals_its_source() -> None:
    if not (_SOURCE / "kit.json").is_file():
        pytest.skip("docs/local_agent_kit is not available (backend container)")
    for rel in (SCHEMA_PATH, "kit.json", "layout.json", "CONTRACT_VERSION", "CHANGELOG.md", "README.md"):
        assert (_SNAPSHOT / rel).read_bytes() == (_SOURCE / rel).read_bytes(), (
            f"{rel} differs from docs/local_agent_kit — run `make sync-platform-knowledge`"
        )
