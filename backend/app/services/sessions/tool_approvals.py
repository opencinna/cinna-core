"""Whether a tool the agent called still needs the user's approval.

One comparison for the live turn (``MessageService._handle_tool_event``) and
for the messages list, so the "Approve Tools" button can't come back on reload.
"""
from collections.abc import Collection

# The tool's real name, beside the lowercase ``tool_name`` env-core shows. Set
# by the Claude Code adapter for an MCP tool whose name has capitals.
NATIVE_TOOL_NAME_META_KEY = "native_tool_name"


def name_to_approve(tool_name: str, event_metadata: dict | None) -> str:
    """The name an approval of this call is stored under.

    The native name, when it is the same tool as the one shown: a container
    must not be able to have the user approve a different one.
    """
    native = (event_metadata or {}).get(NATIVE_TOOL_NAME_META_KEY)
    if isinstance(native, str) and native.lower() == tool_name.lower():
        return native
    return tool_name


def is_tool_approved(name: str, allowed_tools: Collection[str]) -> bool:
    """Whether ``allowed_tools`` covers the tool.

    A name with capitals is the tool's real one: approved as written, or in
    the lowercase an older approval was stored in. A lowercase name may be all
    that is known of a tool with capitals (an old environment, a stored
    message), so it matches in any case.
    """
    lowered = name.lower()
    if name != lowered:
        return name in allowed_tools or lowered in allowed_tools
    return any(allowed.lower() == lowered for allowed in allowed_tools)
