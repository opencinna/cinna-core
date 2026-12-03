"""
/rebuild-env command - rebuild the active environment for the current agent.

Performs the same operation as clicking the "Rebuild" button on the environment
panel. Rebuilds the Docker image with updated core files while preserving
workspace data. Fails if any session connected to this environment is actively
streaming.
"""
import logging
from uuid import UUID

from sqlmodel import select

from app.models import AgentEnvironment
from app.models.sessions.session import Session
from app.services.agents.command_service import CommandHandler, CommandContext, CommandResult
from app.services.sessions.active_streaming_manager import active_streaming_manager
from app.core.db import create_session as create_db_session
from app.utils import create_task_with_error_logging

logger = logging.getLogger(__name__)


class RebuildEnvCommandHandler(CommandHandler):
    include_in_llm_context = False  # Infrastructure operation; output is a notification, not content
    """Handler for /rebuild-env — rebuild the agent's active environment."""

    @property
    def name(self) -> str:
        return "/rebuild-env"

    @property
    def description(self) -> str:
        return "Rebuild the active environment for this agent"

    async def execute(self, context: CommandContext, args: str) -> CommandResult:
        from app.services.environments.environment_service import EnvironmentService

        # Phase 1: Validate state and check for active streaming
        with create_db_session() as db:
            environment = db.get(AgentEnvironment, context.environment_id)
            if not environment:
                return CommandResult(content="Environment not found.", is_error=True)

            # Extra safety for chat context where user can't see the environment panel
            if environment.status not in ("running", "stopped", "error", "suspended"):
                return CommandResult(
                    content=f"Cannot rebuild environment — current status is **{environment.status}**. "
                            f"Environment must be running, stopped, suspended, or in error state to rebuild.",
                    is_error=True,
                )

            # Check for active streaming on any session connected to this environment
            session_ids = set(
                db.exec(
                    select(Session.id).where(Session.environment_id == context.environment_id)
                ).all()
            )

            if session_ids and await active_streaming_manager.is_any_session_streaming(session_ids):
                return CommandResult(
                    content="Cannot rebuild environment — an active streaming session is in progress. "
                            "Please wait for the current response to complete or interrupt it first.",
                    is_error=True,
                )

        # Phase 2: Fire off the rebuild in the background and return immediately.
        # The environment status changes are pushed to the UI via realtime events,
        # so the user will see progress without waiting for the HTTP response.
        create_task_with_error_logging(
            _rebuild_environment_background(context.environment_id, context.user_id),
            task_name=f"rebuild_env_command_{context.environment_id}",
        )
        return CommandResult(
            content="Environment rebuild initiated. The environment will be back online shortly."
        )


async def _rebuild_environment_background(
    env_id: UUID, user_id: UUID | None = None
) -> None:
    """Run the environment rebuild as a background task (audited: chat_command)."""
    from app.services.environments.env_audit import env_action_context
    from app.services.environments.env_audit.catalog import ACTOR_USER, TRIGGER_CHAT_COMMAND

    with env_action_context(
        actor_type=ACTOR_USER, actor_user_id=user_id, trigger=TRIGGER_CHAT_COMMAND
    ):
        await _rebuild_environment_audited(env_id)


async def _rebuild_environment_audited(env_id: UUID) -> None:
    """The rebuild body (runs inside the chat_command audit context)."""
    from app.services.agents.agent_details.cache import AgentDetailsCacheService
    from app.services.agents.cli_commands_service import CLICommandsService
    from app.services.environments.environment_service import EnvironmentService

    try:
        with create_db_session() as db:
            await EnvironmentService.rebuild_environment(session=db, env_id=env_id)

        # After a successful rebuild, refresh CLI commands cache so the command list
        # reflects any changes the rebuild introduced to workspace scripts.
        try:
            with create_db_session() as db:
                env = db.get(AgentEnvironment, env_id)
                if env:
                    await CLICommandsService.refresh_after_action(env, db_session=db)
                    await AgentDetailsCacheService.refresh_after_action(
                        env, db_session=db, force=True
                    )
        except Exception as exc:
            logger.debug("cli_commands post-rebuild refresh failed for env %s: %s", env_id, exc)
    except Exception as e:
        logger.error(f"Background rebuild failed for environment {env_id}: {e}", exc_info=True)
