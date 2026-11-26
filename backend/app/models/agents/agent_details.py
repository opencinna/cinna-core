"""Agent Details response models (``GET .../details``).

One readable capabilities page per agent: the publisher's own file
(``docs/AGENT_DETAILS.html`` or ``.md``) when it is usable, else a summary the
platform generates from the agent's definition. The shape is the cross-repo
contract C2 exactly; desktop and mobile parse it, so no extra keys.
"""

from typing import Literal

from sqlmodel import SQLModel

#: Why a custom file was not used, or a second one ignored (contract C1).
DetailsWarning = Literal["both_present", "too_large", "invalid_encoding"]


class AgentDetailsGenerated(SQLModel):
    """The platform summary, always present (the "Platform summary" switch)."""

    format: Literal["markdown"]
    content: str


class AgentDetailsPublic(SQLModel):
    """What a client shows. With ``source="generated"``, ``content`` equals
    ``generated.content``. ``revision_number`` is null for live data (own agent,
    publisher install) and the version's number otherwise. ``etag`` is also
    sent as the ``ETag`` header; ``If-None-Match`` with it answers 304."""

    source: Literal["custom", "generated"]
    format: Literal["html", "markdown"]
    content: str
    generated: AgentDetailsGenerated
    warnings: list[DetailsWarning]
    revision_number: int | None
    etag: str
