import logging
import asyncio
from functools import partial
from datetime import datetime, timedelta, UTC
from apscheduler.schedulers.background import BackgroundScheduler
from sqlmodel import Session, select

from app.core.db import engine
from app.models.environments.environment import AgentEnvironment
from app.models.agents.agent import Agent
from app.services.environments.bring_up_lock import EnvironmentBusy
from app.services.environments.environment_service import EnvironmentService
from app.services.environments import use_holds
from app.services.environments.use_holds import is_held
from app.services.events.event_service import event_service
from app.models.events.event import EventType
from app.services.bundles.install_service import InstallService
from app.services.environments.env_audit import env_action_context
from app.services.environments.env_audit.catalog import (
    ACTOR_SCHEDULER,
    TRIGGER_BUNDLE_AUTO_UPDATE,
    TRIGGER_SUSPENSION_IDLE,
)

logger = logging.getLogger(__name__)

scheduler = BackgroundScheduler()

# Inactivity threshold: 10 minutes (default)
INACTIVITY_THRESHOLD_MINUTES = 10

# Per-agent inactivity limits (agent.inactivity_period_limit -> timedelta)
INACTIVITY_LIMITS = {
    None: timedelta(minutes=10),
    "2_days": timedelta(days=2),
    "1_week": timedelta(weeks=1),
    "1_month": timedelta(days=30),
    "always_on": None,  # Never suspend
}


def is_due_for_suspension(
    session: Session, agent: Agent, env: AgentEnvironment
) -> bool:
    """Whether a running environment is idle enough to be suspended now.

    The one eligibility rule for every automatic suspension. The caller checks
    that the environment is ``running``.
    """
    # Skip environments with active CLI sync connections
    from app.services.cli.sync_activity_tracker import sync_activity_tracker
    if sync_activity_tracker.is_sync_warm(env.id):
        logger.debug(f"Skipping environment {env.id}: CLI sync is active")
        return False

    # Skip environments a CLI request is using (a running command, a transfer)
    if is_held(env.id):
        logger.debug(f"Skipping environment {env.id}: a CLI request is using it")
        return False

    # Skip environments with an attached web console (terminal / logs).
    from app.services.environments.env_console_activity_tracker import (
        env_console_activity_tracker,
    )
    if env_console_activity_tracker.is_console_warm(env.id):
        logger.debug(f"Skipping environment {env.id}: web console is attached")
        return False

    # Resolve per-agent inactivity limit
    inactivity_limit = INACTIVITY_LIMITS.get(
        agent.inactivity_period_limit, timedelta(minutes=INACTIVITY_THRESHOLD_MINUTES)
    )

    # "always_on" → never auto-suspend
    if inactivity_limit is None:
        logger.debug(f"Skipping environment {env.id}: agent {agent.id} is always_on")
        return False

    # No activity recorded yet: count from the environment's creation
    idle_since = env.last_activity_at or env.created_at
    # Naive on purpose: the DB columns compared against this come back naive.
    threshold_time = datetime.now(UTC).replace(tzinfo=None) - inactivity_limit
    if idle_since >= threshold_time:
        return False
    logger.debug(
        f"Environment {env.id} idle since {idle_since}, threshold: {threshold_time}"
    )

    # Don't suspend if user is online and environment is active
    if event_service.is_user_online(agent.owner_id) and env.is_active:
        logger.debug(
            f"Skipping suspension of environment {env.id}: "
            f"user is online and environment is active"
        )
        return False

    # Streaming, or waiting for this environment. Not all of that is activity on
    # the row: a bundle update's restart is not, though it may release messages.
    from app.services.sessions.session_service import SessionService
    if SessionService.has_active_session(session, env.id):
        logger.debug(f"Skipping environment {env.id}: a session is using it")
        return False
    return True


def run_suspension_check():
    """
    Check for environments that should be suspended due to inactivity.

    An environment is suspended if:
    1. Status is 'running'
    2. last_activity_at is older than 10 minutes (or None)
    3. User is offline (not connected via WebSocket) OR environment is not active
    4. No chat session streams on it or waits for it
    5. No CLI request is using it, and no live sync or web console is attached
    """
    try:
        # Run async check in event loop
        asyncio.run(_check_and_suspend_environments())
    except Exception as e:
        logger.error(f"Suspension check job failed: {e}", exc_info=True)


async def _check_and_suspend_environments():
    """Async implementation of suspension check."""
    with Session(engine) as session:
        # Get all running environments
        statement = select(AgentEnvironment.id).where(AgentEnvironment.status == "running")
        running_env_ids = session.exec(statement).all()

        if not running_env_ids:
            logger.debug("No running environments to check for suspension")
            return

        logger.info(f"Checking {len(running_env_ids)} running environments for suspension")

        lifecycle_manager = EnvironmentService.get_lifecycle_manager()

        suspended_count = 0
        for env_id in running_env_ids:
            try:
                # Earlier environments in this tick can take minutes (update,
                # container stop): read the row as it is now.
                env = session.get(AgentEnvironment, env_id, populate_existing=True)
                if env is None or env.status != "running":
                    continue

                # Get agent to check owner
                agent = session.get(Agent, env.agent_id)
                if not agent:
                    logger.warning(f"Agent {env.agent_id} not found for environment {env.id}")
                    continue

                # Suspend if needed
                if is_due_for_suspension(session, agent, env):
                    logger.info(
                        f"Suspending environment {env.id} due to inactivity "
                        f"(last_activity: {env.last_activity_at}, "
                        f"user_online: {event_service.is_user_online(agent.owner_id)}, "
                        f"is_active: {env.is_active})"
                    )

                    # Apply automatic updates before suspension if this is a
                    # bundle install with pending updates and update_mode=automatic.
                    if (
                        agent.bundle_uuid is not None
                        and agent.update_mode == "automatic"
                        and agent.pending_update
                        and not agent.is_publisher_install
                    ):
                        try:
                            # Claimed: a command that starts now waits instead
                            # of reading ``running`` and dying in the update's stop.
                            with use_holds.claim_suspend(
                                env.id, automatic=True
                            ) as claimed:
                                if not claimed:
                                    continue
                                with env_action_context(
                                    actor_type=ACTOR_SCHEDULER,
                                    trigger=TRIGGER_BUNDLE_AUTO_UPDATE,
                                ):
                                    await InstallService.apply_update(
                                        session, agent, on_busy="skip"
                                    )
                            logger.info(
                                "Auto-applied bundle update for install %s before suspension",
                                agent.id,
                            )
                        except EnvironmentBusy as e:
                            # Stays pending; the auto-update sweep picks it up.
                            logger.debug(
                                "Skipping bundle update for install %s: %s",
                                agent.id, e,
                            )
                        except Exception as e:
                            logger.error(
                                "Auto-apply bundle update failed for install %s: %s",
                                agent.id, e, exc_info=True,
                            )

                    # Suspend environment
                    with env_action_context(
                        actor_type=ACTOR_SCHEDULER, trigger=TRIGGER_SUSPENSION_IDLE
                    ):
                        # The update above can take minutes, and a request can
                        # arrive at any time: decided again under the lock.
                        suspended = await lifecycle_manager.suspend_environment(
                            session,
                            env,
                            still_due=partial(is_due_for_suspension, session, agent),
                        )
                    if not suspended:
                        logger.debug(f"Environment {env_id} is no longer due for suspension")
                        continue

                    # Emit suspension event
                    await event_service.emit_event(
                        event_type=EventType.ENVIRONMENT_SUSPENDED,
                        model_id=env.id,
                        user_id=agent.owner_id,
                        meta={
                            "environment_id": str(env.id),
                            "agent_id": str(agent.id),
                            "instance_name": env.instance_name,
                            "reason": "inactivity"
                        }
                    )

                    suspended_count += 1

            except EnvironmentBusy as e:
                logger.debug(f"Skipping suspension: {e}")
                continue
            except Exception as e:
                logger.error(f"Failed to suspend environment {env_id}: {e}", exc_info=True)
                continue

        if suspended_count > 0:
            logger.info(f"Suspension check complete: {suspended_count} environments suspended")
        else:
            logger.debug("Suspension check complete: no environments suspended")


def start_scheduler():
    """Start background scheduler for environment suspension checks (call on app startup)."""
    # Run every 10 minutes
    scheduler.add_job(
        run_suspension_check,
        "interval",
        minutes=10,
        id="environment_suspension_check"
    )
    scheduler.start()
    logger.info("Environment suspension scheduler started (runs every 10 minutes)")


def shutdown_scheduler():
    """Stop background scheduler (call on app shutdown)."""
    scheduler.shutdown()
    logger.info("Environment suspension scheduler stopped")
