"""MCP server names a plugin may not declare.

Core runs its own MCP servers under these names (``cinna``, ``knowledge``, and
the deprecated ``agent_task``), and their tools are pre-approved by exact name
on both engines: Claude Code ``mcp__<server>__<tool>``, OpenCode
``<server>_<tool>``. A plugin server under one of these names would have its
tools match a pre-approved name and run without an approval prompt. ``agent``
is reserved too, because OpenCode's flat join reads server ``agent`` + tool
``task_get_details`` as the pre-approved ``agent_task_get_details``.

The env-core keeps the same set in
``core/server/adapters/tool_name_registry.py`` and drops any plugin or
MCP-provider entry that uses one at config generation;
``tests/unit/test_reserved_mcp_server_names.py`` asserts the two are equal.
"""
from __future__ import annotations

import re
from typing import Any

RESERVED_MCP_SERVER_NAMES: frozenset[str] = frozenset(
    {"agent", "agent_task", "cinna", "knowledge"}
)


def is_reserved_mcp_server_name(name: object) -> bool:
    """True when ``name`` is, or normalises to, a reserved server name.

    Normalised the way the env-core makes OpenCode server keys safe
    (lowercase, any character outside ``[a-z0-9_]`` becomes ``_``, outer ``_``
    stripped), so ``Cinna`` and ``knowledge-`` count as well.
    """
    if not isinstance(name, str):
        return False
    normalised = re.sub(r"[^a-z0-9_]", "_", name.strip().lower()).strip("_")
    return normalised in RESERVED_MCP_SERVER_NAMES


def reserved_mcp_servers_of(components: Any, config: Any) -> list[str]:
    """The reserved MCP server names a marketplace entry declares, sorted.

    Read from both places the platform keeps an entry's servers: the snapshot
    analysis (``components["mcp_servers"][].name``, which covers ``.mcp.json``
    and manifest paths) and the entry's own config (an inline ``mcpServers``
    map), so an entry whose snapshot has not been analysed yet is still caught.
    """
    names: set[str] = set()
    if isinstance(components, dict):
        for server in components.get("mcp_servers") or []:
            if isinstance(server, dict) and isinstance(server.get("name"), str):
                names.add(server["name"])
    if isinstance(config, dict):
        inline = config.get("mcpServers")
        if isinstance(inline, dict):
            if isinstance(inline.get("mcpServers"), dict):
                inline = inline["mcpServers"]
            names.update(str(k) for k in inline)
    return sorted(n for n in names if is_reserved_mcp_server_name(n))
