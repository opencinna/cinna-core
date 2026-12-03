"""Agent-environment audit log: vocabulary, actor context and writer.

- ``catalog``: kinds, statuses, actor types, triggers, actions, ``is_noise``,
  ``snapshot_versions``.
- ``context``: the ``env_action_context`` contextvar API.
- ``writer``: ``EnvAuditWriter`` (own session, best-effort).

The query side is ``services/environments/agent_env_action_log_service.py``.
"""

from app.services.environments.env_audit.context import (
    EnvActionCtx,
    actor_from_ui,
    actor_from_user,
    bind_env_action_context,
    current_env_action,
    env_action_context,
    env_action_default,
)
from app.services.environments.env_audit.writer import EnvAuditWriter

__all__ = [
    "EnvActionCtx",
    "EnvAuditWriter",
    "actor_from_ui",
    "actor_from_user",
    "bind_env_action_context",
    "current_env_action",
    "env_action_context",
    "env_action_default",
]
