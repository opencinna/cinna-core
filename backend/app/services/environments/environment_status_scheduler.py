import logging
import asyncio
from datetime import datetime, UTC
from apscheduler.schedulers.background import BackgroundScheduler
from sqlmodel import select

from app.core.db import create_session
from app.models.environments.environment import AgentEnvironment
from app.models.agents.agent import Agent
from app.services.environments.bring_up_lock import EnvironmentBusy, bring_up_lock
from app.services.environments.environment_lifecycle import (
    _critical_warned_env_ids,
    _set_status,
)
from app.services.environments.environment_service import EnvironmentService
from app.services.events.event_service import event_service
from app.models.events.event import EventType

logger = logging.getLogger(__name__)

scheduler = BackgroundScheduler()

STATUS_CHECK_INTERVAL_MINUTES = 10


def run_status_check():
    """
    Check all environments that the DB considers 'running' and verify
    that the underlying container is actually alive and healthy.

    If a container has crashed or become unreachable, set the environment
    status to 'error' and notify the owner via WebSocket.
    """
    try:
        asyncio.run(_check_environment_statuses())
    except Exception as e:
        logger.error(f"Environment status check job failed: {e}", exc_info=True)


async def _check_environment_statuses():
    """Async implementation of environment status check."""
    with create_session() as session:
        statement = select(AgentEnvironment.id).where(AgentEnvironment.status == "running")
        running_env_ids = session.exec(statement).all()

        if not running_env_ids:
            logger.debug("No running environments to check status")
            return

        logger.info(f"Checking status of {len(running_env_ids)} running environments")

        lifecycle_manager = EnvironmentService.get_lifecycle_manager()

        error_count = 0
        for env_id in running_env_ids:
            try:
                env = session.get(AgentEnvironment, env_id, populate_existing=True)
                if env is None or env.status != "running":
                    continue
                running_since = env.status_changed_at

                adapter = lifecycle_manager.get_adapter(env)
                health = await adapter.health_check()
                checked_at = datetime.now(UTC)

                # An unhealthy answer counts only if the container is actually
                # gone/crashed (not just slow)
                container_status = (
                    "running" if health.status == "healthy" else await adapter.get_status()
                )
                if container_status == "running":
                    env.last_health_check = checked_at
                    session.add(env)
                    session.commit()
                    continue

                # The probe may have hit a container that a lifecycle operation
                # was stopping or starting. That operation owns the status, so
                # write only while nobody holds the environment (no waiting) and
                # the row is still the one probed.
                async with bring_up_lock(env_id, "repair", on_busy="skip"):
                    session.refresh(env)
                    if env.status != "running" or env.status_changed_at != running_since:
                        logger.debug(
                            f"Environment {env_id} changed during the status check; skipping"
                        )
                        continue

                    logger.warning(
                        f"Environment {env_id} is unhealthy: "
                        f"health={health.status}, container={container_status}, "
                        f"message={health.message}"
                    )
                    env.last_health_check = checked_at
                    _set_status(
                        env,
                        "error",
                        f"Environment became unreachable: {health.message}",
                    )

                    # Offline supersedes critical: the container is now
                    # confirmed down, so clear any running-but-degraded
                    # critical state (we don't want both a red "Error" badge
                    # and an amber "Action required" badge). Same commit.
                    critical_cleared = False
                    if env.critical_state:
                        env.critical_state = False
                        env.critical_cause = None
                        env.critical_since = None
                        critical_cleared = True
                        # Discard from the lifecycle's transition set so a
                        # future re-failure (after recovery) re-emails.
                        _critical_warned_env_ids.discard(str(env_id))

                    session.add(env)
                    session.commit()
                error_count += 1

                # Get agent for owner_id
                agent = session.get(Agent, env.agent_id)
                if agent:
                    await event_service.emit_event(
                        event_type=EventType.ENVIRONMENT_STATUS_CHANGED,
                        model_id=env.id,
                        user_id=agent.owner_id,
                        meta={
                            "environment_id": str(env.id),
                            "agent_id": str(agent.id),
                            "instance_name": env.instance_name,
                            "status": "error",
                            "reason": "health_check_failed",
                            "message": health.message,
                        },
                    )
                    # Also notify narrow critical-event subscribers that
                    # the amber state is gone (offline superseded it).
                    if critical_cleared:
                        await event_service.emit_event(
                            event_type=EventType.ENVIRONMENT_CRITICAL_STATE_CHANGED,
                            model_id=env.id,
                            user_id=agent.owner_id,
                            meta={
                                "environment_id": str(env.id),
                                "agent_id": str(agent.id),
                                "instance_name": env.instance_name,
                                "critical_state": False,
                                "cause": None,
                                "summary": None,
                            },
                        )

            except EnvironmentBusy as e:
                logger.debug(f"Skipping status check: {e}")
                continue
            except Exception as e:
                logger.error(
                    f"Failed to check status of environment {env_id}: {e}",
                    exc_info=True,
                )
                continue

        if error_count > 0:
            logger.info(
                f"Status check complete: {error_count} environments marked as error"
            )
        else:
            logger.debug("Status check complete: all environments healthy")


def start_scheduler():
    """Start background scheduler for environment status checks (call on app startup)."""
    scheduler.add_job(
        run_status_check,
        "interval",
        minutes=STATUS_CHECK_INTERVAL_MINUTES,
        id="environment_status_check",
    )
    scheduler.start()
    logger.info(
        f"Environment status scheduler started (runs every {STATUS_CHECK_INTERVAL_MINUTES} minutes)"
    )


def shutdown_scheduler():
    """Stop background scheduler (call on app shutdown)."""
    scheduler.shutdown()
    logger.info("Environment status scheduler stopped")
