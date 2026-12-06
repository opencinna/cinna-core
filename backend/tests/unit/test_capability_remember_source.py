"""``CapabilityProposalService.can_remember_source`` (docs/plans/capability_discovery_p2_plan.md §7, D13a).

Pure decision over the server policy and an item snapshot. An ``mcp_server``
add is trustable only with a known non-stdio transport: a snapshot older than
D13a (no ``transport``) stays conservative. The API-observable side (an http
MCP plugin true, a stdio one and a hooks one false, 422 on remember) is
``tests/api/addons/capability_source_trust_test.py::test_can_remember_source_reads_the_mcp_transport``.
"""
import pytest

from app.models.addons.capabilities import CapabilityItem
from app.models.server_config.server_config import ServerConfig
from app.services.addons.capability_proposal_service import CapabilityProposalService


def _item(adds: list[dict], *, kind: str = "plugin", trust: str = "admin") -> dict:
    return {
        "ref": "core-marketplace:00000000-0000-0000-0000-000000000001",
        "kind": kind,
        "name": "p",
        "title": "P",
        "publisher": {"name": None, "verified": False},
        "source": {"type": "marketplace", "id": "marketplace:m", "name": "M", "trust": trust},
        "adds": adds,
    }


_HTTP = {"type": "mcp_server", "name": "web", "transport": "http"}
_SSE = {"type": "mcp_server", "name": "web", "transport": "sse"}
_STDIO = {"type": "mcp_server", "name": "fs", "transport": "stdio"}
_NO_TRANSPORT = {"type": "mcp_server", "name": "old"}
_HOOKS = {"type": "hooks", "name": "PreToolUse"}
_COMMAND = {"type": "command", "name": "go"}


@pytest.mark.parametrize(
    "adds,expected",
    [
        ([_COMMAND], True),
        ([_COMMAND, _HTTP], True),
        ([_SSE], True),
        ([_HTTP, _STDIO], False),
        ([_NO_TRANSPORT], False),
        ([_HTTP, _HOOKS], False),
    ],
    ids=["no-mcp", "http", "sse", "stdio", "missing-transport", "hooks"],
)
def test_mcp_transport_and_hooks_decide(adds: list[dict], expected: bool) -> None:
    config = ServerConfig(addons_agent_proposals="auto_allowed")
    assert CapabilityProposalService.can_remember_source(config, _item(adds)) is expected
    # The model and the dict snapshot give the same answer.
    model = CapabilityItem.model_validate(_item(adds))
    assert CapabilityProposalService.can_remember_source(config, model) is expected


@pytest.mark.parametrize(
    "policy,kind,trust",
    [
        ("propose", "plugin", "admin"),
        ("off", "plugin", "admin"),
        ("auto_allowed", "mcp", "admin"),
        ("auto_allowed", "plugin", "catalog"),
        ("auto_allowed", "knowledge", "admin"),
        ("auto_allowed", "agent", "catalog"),
    ],
)
def test_policy_kind_and_trust_still_gate_an_http_item(policy: str, kind: str, trust: str) -> None:
    config = ServerConfig(addons_agent_proposals=policy)
    assert CapabilityProposalService.can_remember_source(config, _item([_HTTP], kind=kind, trust=trust)) is False


def test_no_item_is_never_trustable() -> None:
    config = ServerConfig(addons_agent_proposals="auto_allowed")
    assert CapabilityProposalService.can_remember_source(config, None) is False
