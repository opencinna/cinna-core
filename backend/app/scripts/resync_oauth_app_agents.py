"""Re-sync the agents linked to a credential of any OAuth application.

A one-off after the ``oauth app default Service URI`` migration, which
rewrites credential ``service_uri`` values but cannot call services. Envs
that start later pick the values up anyway; this pushes them to running ones::

    docker compose exec backend python -m app.scripts.resync_oauth_app_agents
"""

import asyncio
import logging

from sqlmodel import Session, select

from app.core.db import engine
from app.models.credentials.oauth_app import OAuthApp
from app.services.credentials.oauth_app_service import OAuthAppService

logger = logging.getLogger(__name__)


async def resync_all(session: Session) -> int:
    """Run ``OAuthAppService.resync_affected_agents`` for every app."""
    app_ids = session.exec(select(OAuthApp.id)).all()
    for app_id in app_ids:
        await OAuthAppService.resync_affected_agents(session, app_id)
    return len(app_ids)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    with Session(engine) as session:
        count = asyncio.run(resync_all(session))
    logger.info("Re-synced the agents of %d OAuth application(s)", count)


if __name__ == "__main__":
    main()
