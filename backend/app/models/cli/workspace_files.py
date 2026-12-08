"""
Per-agent CLI — workspace file schemas.

Responses of ``GET /api/v1/cli/agents/{agent_id}/workspace/entries`` and
``PUT /api/v1/cli/agents/{agent_id}/workspace/file``. Env-core builds both.
"""
from typing import Literal

from sqlmodel import SQLModel


class WorkspaceEntry(SQLModel):
    """A file or folder; ``size`` and ``files`` of a folder are recursive."""
    path: str
    type: Literal["file", "dir"]
    size: int
    files: int
    # ISO, UTC. A string, so that the CLI gets exactly what env-core sent.
    modified_at: str


class WorkspaceEntries(SQLModel):
    """The totals cover the whole subtree, also when ``entries`` is ``truncated``."""
    path: str
    total_size: int
    total_files: int
    truncated: bool
    entries: list[WorkspaceEntry]


class WorkspaceFileWritten(SQLModel):
    path: str
    size: int
