"""The sync sequence every addon install and uninstall ends with.

A plugin install (``POST /agents/{id}/plugins``), a catalog skill install
(``POST /agents/{id}/skills/install``) and a capability proposal install all
create a link first, then push credentials (only when provisioning changed
something: plugin sync does not carry them) and then the plugins to every
running or suspended environment. That second half lives here, once.
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Protocol

from sqlmodel import Session

from app.models.agents.agent import Agent
from app.models.plugins.llm_plugin import AgentPluginLink, PluginSyncResponse
from app.services.credentials.credentials_service import CredentialsService
from app.services.plugins.llm_plugin_service import LLMPluginService

logger = logging.getLogger(__name__)

#: ``on_step(step, status, detail=None)``: progress callback of a caller that
#: reports steps (``credentials``, ``env_sync``).
StepCallback = Callable[[str, str, str | None], Awaitable[None]]


class _ProvisionReport(Protocol):
    changed: bool


class InstallResult(Protocol):
    """``AgentPluginInstall`` or ``SkillInstallResult``."""

    @property
    def link(self) -> AgentPluginLink: ...

    @property
    def provisioning(self) -> _ProvisionReport: ...


class AddonInstallService:
    @staticmethod
    async def finish_install(
        session: Session,
        *,
        agent: Agent,
        user_id: uuid.UUID,
        result: InstallResult,
        message_prefix: str | None = None,
        on_step: StepCallback | None = None,
    ) -> PluginSyncResponse:
        """Sync credentials (when provisioning changed) and then plugins."""

        async def step(name: str, status: str, detail: str | None = None) -> None:
            if on_step is not None:
                await on_step(name, status, detail)

        await step("credentials", "running")
        if result.provisioning.changed:
            await CredentialsService.sync_credentials_to_agent_environments(
                session, agent.id
            )
            await step("credentials", "done")
        else:
            await step("credentials", "done", "skipped")

        await step("env_sync", "running")
        response = await LLMPluginService.sync_plugins_to_agent_environments(
            session=session,
            agent_id=agent.id,
            user_id=user_id,
            plugin_link=result.link,
            message_prefix=message_prefix,
        )
        await step("env_sync", "done")
        return response

    @staticmethod
    async def uninstall(
        session: Session,
        *,
        agent_id: uuid.UUID,
        user_id: uuid.UUID,
        link_id: uuid.UUID,
    ) -> PluginSyncResponse | None:
        """Remove a plugin link and sync; ``None`` when the link is not there."""
        result = LLMPluginService.uninstall_plugin_link(
            session=session,
            agent_id=agent_id,
            link_id=link_id,
        )
        if not result.deleted:
            return None
        # Released placeholders (catalog skill or marketplace plugin slots)
        # leave the agent: plugin sync does not carry credentials, so push
        # them first.
        if result.credentials_changed:
            await CredentialsService.sync_credentials_to_agent_environments(
                session, agent_id
            )
        return await LLMPluginService.sync_plugins_to_agent_environments(
            session=session,
            agent_id=agent_id,
            user_id=user_id,
            message_prefix="Plugin uninstalled.",
        )
