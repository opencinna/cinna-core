"""
Cinna messages — the `cinna` MCP server's ``messages_send`` tool, engine-agnostic.

Served on the same `cinna` server as the task tools, by both bindings:

* Claude Code — the in-process SDK server built by ``cinna_tasks_claude.py``,
  in a conversation whose verified session context carries
  ``messages_send: true``; ``reply_to`` is added to the input schema only when
  that context also names an ``opened_message_id``;
* OpenCode — the stdio bridge ``mcp_bridge/cinna_server.py``, in every
  conversation chat (it caches its tool list per process), never with
  ``reply_to``; the backend refuses where drafting isn't allowed.

The tool's name, description and input schema are read from
``messages.schema.json`` (authored in cinna-core's
``docs/local_agent_kit/protocols/``, installed at
``/app/core/protocols/messages.schema.json``). In the cloud a call does not
send anything: it posts to the backend's ``/api/v1/agent/messages/drafts``,
which prepares a draft for the agent owner to approve and answers ``pending``
at once. ``pending`` and ``failed`` are normal results (``isError: false``):
the kit says so, and an error result would make the model retry.

No engine SDK imports, and the sibling import works both as a package module
(Claude binding) and as a plain module next to the stdio bridge.
"""
from __future__ import annotations

import copy
import json
import logging
import os
from pathlib import Path
from typing import Any

import httpx

from core.agent_token import current_agent_token

try:  # package import (core.server.tools.*)
    from .cinna_tasks_protocol import load_tool_specs
except ImportError:  # plain module beside the stdio bridge
    from cinna_tasks_protocol import load_tool_specs  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

# Where the schema sits inside an environment's core directory.
SCHEMA_RELATIVE_PATH = Path("protocols") / "messages.schema.json"

_REPO_KIT_SNAPSHOT = (
    Path("platform-knowledge-env") / "app" / "workspace" / "knowledge" / "local-kit"
)
_HERE = Path(__file__).resolve()

SEND_TOOL = "messages_send"
REPLY_TO = "reply_to"
_DRAFTS_PATH = "/api/v1/agent/messages/drafts"
_WORKSPACE_PREFIX = "/app/workspace/"
# The tool's input fields the backend route accepts (it forbids any other).
_FIELDS = ("to", "title", "summary", "body", "files", REPLY_TO)

_NOTHING_SENT = "Nothing was sent."
# Sentences for the bare codes the backend puts in ``detail``.
_REFUSALS = {
    "not_owner_run": (
        "Sending messages isn't available in this conversation: only the agent owner's "
        f"own runs can prepare messages. {_NOTHING_SENT}"
    ),
    "building_mode": f"Sending messages isn't available in building mode. {_NOTHING_SENT}",
    "reply_to_not_opened": (
        "reply_to must be the id of the message opened in this chat; omit it for a new "
        f"message. {_NOTHING_SENT}"
    ),
    "reply_recipient_mismatch": (
        "When you answer an opened message, `to` must be its sender; omit reply_to for a "
        f"new message. {_NOTHING_SENT}"
    ),
    "recipient_self": f"The user can't send a message to themself. {_NOTHING_SENT}",
    "recipient_unavailable": f"That person can't receive messages. {_NOTHING_SENT}",
    "too_many_drafts": (
        "Too many messages are waiting for the user's approval; ask them to send or "
        f"decline some first. {_NOTHING_SENT}"
    ),
    "invalid_session": f"This conversation can't prepare messages. {_NOTHING_SENT}",
}


def messages_schema_path() -> Path:
    """The ``messages.schema.json`` this environment serves."""
    override = os.getenv("CINNA_MESSAGES_SCHEMA_PATH")
    if override:
        return Path(override)
    core_dir = _HERE.parents[2]  # tools -> server -> core
    installed = core_dir / SCHEMA_RELATIVE_PATH
    if installed.is_file():
        return installed
    templates_dir = _HERE.parents[4]  # core -> app_core_base -> env-templates
    return templates_dir / _REPO_KIT_SNAPSHOT / SCHEMA_RELATIVE_PATH


def load_message_specs(
    path: Path | None = None, *, with_reply_to: bool = False,
) -> dict[str, dict[str, Any]]:
    """``{tool name: {"description", "inputSchema"}}`` from ``messages.schema.json``.

    ``with_reply_to`` adds the schema's ``x-conditional-properties`` entries to
    their tool's input properties (a chat where a message was opened). Never
    required, so the base input stays valid.
    """
    schema_file = path or messages_schema_path()
    specs = load_tool_specs(schema_file)
    if not with_reply_to:
        return specs
    document = json.loads(schema_file.read_text(encoding="utf-8"))
    for name, entry in (document.get("x-conditional-properties") or {}).items():
        spec = specs.get(entry.get("tool"))
        if spec is None:
            continue
        input_schema = copy.deepcopy(spec["inputSchema"])
        input_schema.setdefault("properties", {})[name] = copy.deepcopy(entry["schema"])
        spec["inputSchema"] = input_schema
    return specs


def _result(status: str, message: str, draft_id: str | None = None) -> str:
    body: dict[str, Any] = {"status": status, "message": message}
    if draft_id:
        body["draft_id"] = draft_id
    return json.dumps(body, ensure_ascii=False)


def _failed(message: str) -> tuple[str, bool]:
    return _result("failed", message), False


def _refusal(response: httpx.Response) -> str:
    """The sentence for an HTTP error: a known code, the backend's sentence, or the status."""
    try:
        detail = response.json().get("detail")
    except Exception:  # noqa: BLE001 — a proxy's HTML page, an empty body
        detail = None
    if isinstance(detail, str) and detail in _REFUSALS:
        return _REFUSALS[detail]
    if response.status_code == 413:
        text = detail.strip() if isinstance(detail, str) and detail.strip() else "The files are too large to attach."
        return f"{text} {_NOTHING_SENT}"
    if isinstance(detail, list):  # FastAPI request validation
        detail = "; ".join(
            f"{'.'.join(str(p) for p in item.get('loc', ())[1:]) or 'request'}: {item.get('msg', '')}"
            for item in detail
        )
    if not isinstance(detail, str) or not detail.strip():
        detail = f"The message service answered HTTP {response.status_code}"
    return f"{detail.strip().rstrip('.')}. {_NOTHING_SENT}"


class CinnaMessagesClient:
    """Forwards ``messages_send`` to the backend. Returns ``(text, is_error)``.

    ``text`` is always the result JSON ``{status, message[, draft_id]}`` and
    ``is_error`` is False for every outcome the kit names; only an unknown tool
    name is an error. Synchronous, like ``CinnaArtifactsClient``: the backend
    copies the files out of the workspace, hence the 120 s timeout.
    """

    def __init__(
        self,
        backend_url: str | None = None,
        auth_token: str | None = None,
        env_id: str | None = None,
        timeout: float = 120.0,
    ) -> None:
        self.backend_url = backend_url if backend_url is not None else os.getenv("BACKEND_URL", "http://backend:8000")
        # None → read the agent token per request (it rotates in a kept container).
        self._auth_token_override = auth_token
        self.env_id = env_id if env_id is not None else os.getenv("ENV_ID", "")
        self.timeout = timeout

    @property
    def auth_token(self) -> str:
        if self._auth_token_override is not None:
            return self._auth_token_override
        return current_agent_token()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.auth_token}",
            "X-Agent-Env-Id": self.env_id,
            "Content-Type": "application/json",
        }

    @staticmethod
    def _workspace_relative(raw: Any) -> str:
        path = str(raw).strip()
        if path.startswith(_WORKSPACE_PREFIX):
            path = path[len(_WORKSPACE_PREFIX):]
        while path.startswith("./"):
            path = path[2:]
        return path.rstrip("/")

    def payload(self, args: dict[str, Any], session_id: str) -> dict[str, Any]:
        """The route's JSON: the tool's fields, files workspace-relative, plus the session."""
        body = {key: args[key] for key in _FIELDS if args.get(key) is not None}
        body["files"] = [self._workspace_relative(path) for path in body.get("files") or []]
        body["session_id"] = session_id
        return body

    def call(self, name: str, args: dict[str, Any], session_id: str | None) -> tuple[str, bool]:
        if name != SEND_TOOL:
            return f"Error: unknown tool {name}", True
        if not self.backend_url or not self.auth_token:
            return _failed(f"The message service is not configured in this environment. {_NOTHING_SENT}")
        if not session_id:
            return _failed(f"This conversation can't prepare messages. {_NOTHING_SENT}")

        try:
            with httpx.Client(timeout=self.timeout) as client:
                response = client.post(
                    f"{self.backend_url}{_DRAFTS_PATH}",
                    json=self.payload(args or {}, session_id),
                    headers=self._headers(),
                )
        except httpx.TimeoutException:
            return _failed(
                "The request timed out; the message may have been prepared for the user to "
                "approve anyway. Nothing has been sent. Don't call messages_send again for this "
                "message; tell the user to check their messages to approve."
            )
        except httpx.RequestError as exc:
            return _failed(f"Could not reach the message service: {exc}. {_NOTHING_SENT}")

        if response.status_code in (200, 201):
            try:
                data = response.json()
                return _result("pending", str(data["message"]), str(data["draft_id"])), False
            except Exception:  # noqa: BLE001 — an unexpected body
                logger.warning("%s answered %s without a draft: %s", name, response.status_code, response.text[:500])
                return _failed(f"The message service gave an unexpected answer. {_NOTHING_SENT}")
        logger.warning("%s failed HTTP %s: %s", name, response.status_code, response.text[:500])
        if response.status_code == 401:
            return _failed(f"Authentication with the message service failed. {_NOTHING_SENT}")
        return _failed(_refusal(response))
