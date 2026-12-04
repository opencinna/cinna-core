"""Container-output capture for the agent-environment audit log (plan §6).

Two entry points, both best-effort (they swallow and log every error, never
raise into the lifecycle and never change its result):

- ``capture_window`` — scheduled fire-and-forget by the operation wrapper
  after an operation finishes; reads the container output of the operation's
  time window (``started_at - 1 s`` .. ``finished_at + 2 s``), bounded by a
  10 s timeout.
- ``capture_pre_removal_tail`` — awaited by the lifecycle right before the
  container is removed (rebuild, delete); reads the last 500 lines, bounded
  by a 3 s timeout.

Content is capped (last 256 KiB / 2 000 lines), redacted (agent credential
secrets, ``KEY|TOKEN|SECRET|PASSWORD`` values from the instance ``.env``, the
env auth token, plus a regex pass), stored as an ``AgentEnvActionOutput``
row, and the log row is flagged ``has_output=true``. Secret values are never
logged.
"""

import asyncio
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.core import db as core_db
from app.core.config import settings
from app.models import AgentEnvActionLog, AgentEnvActionOutput, AgentEnvironment
from app.services.environments.env_audit.catalog import TRIGGER_USER_CLEANUP
from app.services.environments.env_audit.context import current_env_action

logger = logging.getLogger(__name__)

SOURCE_WINDOW = "window"
SOURCE_PRE_REMOVAL_TAIL = "pre_removal_tail"

MAX_OUTPUT_BYTES = 256 * 1024
MAX_OUTPUT_LINES = 2000
PRE_REMOVAL_TAIL_LINES = 500
WINDOW_TIMEOUT_S = 10
PRE_REMOVAL_TIMEOUT_S = 3
WINDOW_LEAD = timedelta(seconds=1)
WINDOW_TRAIL = timedelta(seconds=2)

_ENV_SECRET_KEY_RE = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD)", re.IGNORECASE)
_REGEX_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"Bearer \S+"), "Bearer ***REDACTED***"),
    (re.compile(r"sk-ant-[\w-]{20,}"), "***REDACTED***"),
    (re.compile(r"sk-[\w-]{20,}"), "***REDACTED***"),
)


# ── Pure helpers ─────────────────────────────────────────────────────────────


def cap_output(text: str) -> tuple[str, bool]:
    """Keep the **last** ``MAX_OUTPUT_LINES`` lines and ``MAX_OUTPUT_BYTES``."""
    truncated = False
    lines = text.splitlines(keepends=True)
    if len(lines) > MAX_OUTPUT_LINES:
        lines = lines[-MAX_OUTPUT_LINES:]
        truncated = True
    capped = "".join(lines)
    encoded = capped.encode("utf-8", errors="replace")
    if len(encoded) > MAX_OUTPUT_BYTES:
        capped = encoded[-MAX_OUTPUT_BYTES:].decode("utf-8", errors="ignore")
        truncated = True
    return capped, truncated


def _env_file_secrets(environment_id: uuid.UUID) -> set[str]:
    """Values of secret-looking variables in the instance ``.env``."""
    path = Path(settings.ENV_INSTANCES_DIR) / str(environment_id) / ".env"
    secrets: set[str] = set()
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return secrets
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip().strip('"').strip("'")
        if value and _ENV_SECRET_KEY_RE.search(key):
            secrets.add(value)
    return secrets


def _collect_secrets(
    session: Any, environment: AgentEnvironment | None, environment_id: uuid.UUID
) -> set[str]:
    """Every secret value the output might carry (never logged)."""
    secrets: set[str] = set()
    agent_id = getattr(environment, "agent_id", None)
    if agent_id is not None:
        try:
            from app.services.credentials.credentials_service import CredentialsService
            from app.services.improvement.secret_scrubber import (
                collect_credential_secrets,
            )

            secrets |= collect_credential_secrets(
                CredentialsService.get_agent_credentials_with_data(session, agent_id)
            )
        except Exception as e:
            logger.debug(f"Env audit capture: credential secrets unavailable: {type(e).__name__}")
    secrets |= _env_file_secrets(environment_id)
    config = getattr(environment, "config", None) or {}
    token = config.get("auth_token") if isinstance(config, dict) else None
    if isinstance(token, str) and token:
        secrets.add(token)
    return secrets


def redact_output(text: str, secrets: set[str]) -> tuple[str, int]:
    """Scrub secret values, then the regex patterns; return ``(text, hits)``."""
    from app.services.improvement.secret_scrubber import scrub

    scrubbed, hits = scrub({"text": text}, secrets)
    result = scrubbed["text"]
    for pattern, replacement in _REGEX_REDACTIONS:
        result, count = pattern.subn(replacement, result)
        hits += count
    return result, hits


COMMAND_MAX_CHARS = 512


def redact_command(command: str, environment: Any) -> str:
    """A command for ``meta.command``: first 512 chars, secrets redacted.

    No DB access: the instance ``.env`` secrets, the env auth token and the
    regex pass (credential values are not looked up for a command line).
    """
    env_id = getattr(environment, "id", None)
    secrets = _env_file_secrets(env_id) if env_id is not None else set()
    config = getattr(environment, "config", None) or {}
    token = config.get("auth_token") if isinstance(config, dict) else None
    if isinstance(token, str) and token:
        secrets.add(token)
    redacted, _ = redact_output(command[:COMMAND_MAX_CHARS], secrets)
    return redacted


# ── Persistence ──────────────────────────────────────────────────────────────


def _store_output(
    *,
    log_id: uuid.UUID,
    environment_id: uuid.UUID,
    source: str,
    raw: str,
    container_name: str | None,
    window_start: datetime | None,
    window_end: datetime | None,
) -> None:
    """Redact + cap ``raw`` and write the output row (own session)."""
    with core_db.create_session() as session:
        log_row = session.get(AgentEnvActionLog, log_id)
        if log_row is None:
            return
        environment = session.get(AgentEnvironment, environment_id)
        if environment is None:
            # Row gone (discard / user cleanup): agent credentials and the
            # auth token cannot be collected, so never store weaker redaction.
            return
        secrets = _collect_secrets(session, environment, environment_id)
        # Redact first: a byte cut after redaction cannot split a secret.
        redacted, hits = redact_output(raw, secrets)
        content, truncated = cap_output(redacted)
        session.add(
            AgentEnvActionOutput(
                action_log_id=log_id,
                operation_id=log_row.operation_id,
                environment_id=environment_id,
                source=source,
                container_name=container_name,
                window_start=window_start,
                window_end=window_end,
                content=content,
                byte_size=len(content.encode("utf-8", errors="replace")),
                truncated=truncated,
                redaction_hits=hits,
            )
        )
        log_row.has_output = True
        session.add(log_row)
        session.commit()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


# ── Entry points ─────────────────────────────────────────────────────────────


async def capture_window(
    log_id: uuid.UUID,
    environment_id: uuid.UUID,
    started_at: datetime,
    finished_at: datetime,
) -> None:
    """Capture the operation window's container output (best-effort)."""
    try:
        await asyncio.wait_for(
            _capture_window(log_id, environment_id, started_at, finished_at),
            WINDOW_TIMEOUT_S,
        )
    except Exception as e:
        logger.info(f"Env audit: window capture skipped for {log_id}: {type(e).__name__}: {e}")


async def _capture_window(
    log_id: uuid.UUID,
    environment_id: uuid.UUID,
    started_at: datetime,
    finished_at: datetime,
) -> None:
    from app.services.environments.environment_service import EnvironmentService

    with core_db.create_session() as session:
        environment = session.get(AgentEnvironment, environment_id)
        if environment is None:
            return
        adapter = EnvironmentService.get_lifecycle_manager().get_adapter(environment)

    since = _aware(started_at) - WINDOW_LEAD
    until = _aware(finished_at) + WINDOW_TRAIL
    raw = await adapter.get_logs_window(since, until, MAX_OUTPUT_LINES)
    if not raw:
        return
    _store_output(
        log_id=log_id,
        environment_id=environment_id,
        source=SOURCE_WINDOW,
        raw=raw,
        container_name=getattr(adapter, "container_name", None),
        window_start=since,
        window_end=until,
    )


async def capture_pre_removal_tail(
    log_id: uuid.UUID | None,
    adapter: Any,
    environment_id: uuid.UUID | None,
) -> None:
    """Capture the container's last lines before it is removed (≤ 3 s)."""
    if log_id is None or environment_id is None:
        return
    if current_env_action().trigger == TRIGGER_USER_CLEANUP:
        return
    try:
        with core_db.create_session() as session:
            if session.get(AgentEnvironment, environment_id) is None:
                return
        raw = await asyncio.wait_for(
            adapter.get_logs_window(None, None, PRE_REMOVAL_TAIL_LINES),
            PRE_REMOVAL_TIMEOUT_S,
        )
        if not raw:
            return
        _store_output(
            log_id=log_id,
            environment_id=environment_id,
            source=SOURCE_PRE_REMOVAL_TAIL,
            raw=raw,
            container_name=getattr(adapter, "container_name", None),
            window_start=None,
            window_end=datetime.now(UTC),
        )
    except Exception as e:
        logger.info(
            f"Env audit: pre-removal tail capture skipped for {log_id}: "
            f"{type(e).__name__}: {e}"
        )
