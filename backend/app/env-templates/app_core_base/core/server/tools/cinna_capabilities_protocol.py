"""
Cinna capability discovery — the `cinna` MCP server's capability tools, engine-agnostic.

``capabilities_search`` and ``capabilities_propose`` (names, descriptions and
input schemas read from ``capabilities.schema.json``, authored in cinna-core's
``docs/local_agent_kit/protocols/`` and installed at
``/app/core/protocols/capabilities.schema.json``, with the loader of
``cinna_tasks_protocol``). Served on the same `cinna` server as the task and
artifact tools, in **building mode only**, by both bindings:

* Claude Code — the in-process SDK server built by ``cinna_tasks_claude.py``
  (toolset ``"capabilities"``);
* OpenCode — the stdio bridge ``mcp_bridge/cinna_server.py`` (its building-mode
  process only).

A call posts to the backend's ``/api/v1/agent/capabilities/<route>`` with the
environment's token and the backend session id in the body. The backend checks
that the session belongs to the calling agent and its owner, and refuses
proposals outside building mode, so nothing here is trusted for access. It
answers 200 with the result object (a refusal is a normal result), or 200
``{"error": {...}}`` with ``invalid_input`` / ``invalid_session``, which becomes
an error result.

No engine SDK imports, and the sibling import works both as a package module
(Claude binding) and as a plain module next to the stdio bridge.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from core.agent_token import current_agent_token

try:  # package import (core.server.tools.*)
    from .cinna_tasks_protocol import _error_detail, load_tool_specs
except ImportError:  # plain module beside the stdio bridge
    from cinna_tasks_protocol import (  # type: ignore[no-redef]
        _error_detail,
        load_tool_specs,
    )

logger = logging.getLogger(__name__)

# Where the schema sits inside an environment's core directory.
SCHEMA_RELATIVE_PATH = Path("protocols") / "capabilities.schema.json"

_REPO_KIT_SNAPSHOT = (
    Path("platform-knowledge-env") / "app" / "workspace" / "knowledge" / "local-kit"
)
_HERE = Path(__file__).resolve()

# Every tool name in the schema starts with this; the rest names its route
# (``capabilities_propose`` -> ``propose``).
TOOL_PREFIX = "capabilities_"
_ROUTE_BASE = "/api/v1/agent/capabilities/"

# The schema's error code for "no session of the calling agent's owner".
INVALID_SESSION = "invalid_session"


def capabilities_schema_path() -> Path:
    """The ``capabilities.schema.json`` this environment serves."""
    override = os.getenv("CINNA_CAPABILITIES_SCHEMA_PATH")
    if override:
        return Path(override)
    core_dir = _HERE.parents[2]  # tools -> server -> core
    installed = core_dir / SCHEMA_RELATIVE_PATH
    if installed.is_file():
        return installed
    templates_dir = _HERE.parents[4]  # core -> app_core_base -> env-templates
    return templates_dir / _REPO_KIT_SNAPSHOT / SCHEMA_RELATIVE_PATH


def load_capability_specs(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """``{tool name: {"description", "inputSchema"}}`` from ``capabilities.schema.json``."""
    specs = load_tool_specs(path or capabilities_schema_path())
    stray = [name for name in specs if not name.startswith(TOOL_PREFIX)]
    if stray:
        raise ValueError(f"capabilities.schema.json tools must start with {TOOL_PREFIX!r}: {stray}")
    return specs


def route_for(name: str) -> str:
    """The backend route a tool posts to, derived from its schema name."""
    return name[len(TOOL_PREFIX):].replace("_", "-")


@dataclass
class CapabilityToolResult:
    """One tool call's outcome, for both bindings (same shape as the dashboards one)."""

    text: str
    is_error: bool
    structured: dict[str, Any] | None = field(default=None)


def _error_result(code: str, message: str) -> CapabilityToolResult:
    body = {"error": {"code": code, "message": message}}
    return CapabilityToolResult(json.dumps(body, ensure_ascii=False), True, body)


class CinnaCapabilitiesClient:
    """Forwards a ``capabilities_*`` call to ``/api/v1/agent/capabilities/*``.

    Synchronous on purpose, like ``CinnaTasksClient``: the Claude binding runs
    it in a worker thread, the OpenCode bridge is its own process.
    """

    def __init__(
        self,
        backend_url: str | None = None,
        auth_token: str | None = None,
        env_id: str | None = None,
        tool_names: frozenset[str] | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.backend_url = backend_url if backend_url is not None else os.getenv("BACKEND_URL", "http://backend:8000")
        # None → read the agent token per request (it rotates in a kept container);
        # an explicit value (tests, callers) pins it.
        self._auth_token_override = auth_token
        self.env_id = env_id if env_id is not None else os.getenv("ENV_ID", "")
        self._tool_names = tool_names
        self.timeout = timeout

    @property
    def tool_names(self) -> frozenset[str]:
        if self._tool_names is None:
            self._tool_names = frozenset(load_capability_specs())
        return self._tool_names

    @property
    def auth_token(self) -> str:
        if self._auth_token_override is not None:
            return self._auth_token_override
        return current_agent_token()

    @auth_token.setter
    def auth_token(self, value: str | None) -> None:
        self._auth_token_override = value

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.auth_token}",
            "X-Agent-Env-Id": self.env_id,
            "Content-Type": "application/json",
        }

    def call(self, name: str, args: dict[str, Any], session_id: str | None) -> tuple[str, bool]:
        """``(text, is_error)``: the shape every `cinna` client shares."""
        result = self.call_result(name, args, session_id)
        return result.text, result.is_error

    def call_result(self, name: str, args: dict[str, Any], session_id: str | None) -> CapabilityToolResult:
        if name not in self.tool_names:
            return CapabilityToolResult(f"Error: unknown tool {name}", True)
        if not self.backend_url or not self.auth_token:
            return CapabilityToolResult(
                "Error: the capability service is not configured in this environment", True
            )
        if not session_id:
            return _error_result(INVALID_SESSION, "This call carries no chat session to propose in.")

        payload = {key: value for key, value in (args or {}).items() if value is not None}
        payload["session_id"] = session_id

        try:
            with httpx.Client(timeout=self.timeout) as client:
                response = client.post(
                    f"{self.backend_url}{_ROUTE_BASE}{route_for(name)}",
                    json=payload,
                    headers=self._headers(),
                )
        except httpx.TimeoutException:
            if name.endswith("_propose"):
                return CapabilityToolResult(
                    "Error: the request timed out and the proposal may or may not have been made; "
                    "do not propose it again in this turn, tell the user instead",
                    True,
                )
            return CapabilityToolResult("Error: the request timed out", True)
        except httpx.RequestError as exc:
            return CapabilityToolResult(f"Error: could not reach the capability service: {exc}", True)

        if response.status_code == 401:
            return CapabilityToolResult("Error: authentication with the capability service failed", True)
        if response.status_code != 200:
            # Status only: a validation error body echoes the input (the reason).
            logger.warning("%s failed HTTP %s", name, response.status_code)
            return CapabilityToolResult(f"Error: {_error_detail(response)}", True)

        try:
            body = response.json()
        except ValueError:
            return CapabilityToolResult("Error: the capability service sent an unreadable answer", True)
        if not isinstance(body, dict):
            return CapabilityToolResult("Error: the capability service sent an unexpected answer", True)
        return CapabilityToolResult(
            json.dumps(body, ensure_ascii=False), isinstance(body.get("error"), dict), body
        )
