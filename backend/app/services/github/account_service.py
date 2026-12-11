"""What the user sees of their GitHub sign-in, and signing out."""
import uuid

from sqlalchemy import delete

from app.core import db as core_db
from app.core.config import settings
from app.models import (
    GitHubAccount,
    GitHubDeviceFlow,
    GitHubInstallationPublic,
    GitHubStatusPublic,
)
from app.services.github import github_api
from app.services.github.coverage_service import GitHubCoverageService, load_account
from app.services.github.device_flow_service import GitHubDeviceFlowService
from app.services.github.errors import GitHubReconnectNeeded, GitHubSignInNeeded
from app.services.github.token_service import require_enabled

_account = GitHubAccount.__table__  # type: ignore[attr-defined]
_flow = GitHubDeviceFlow.__table__  # type: ignore[attr-defined]


class GitHubAccountService:
    @classmethod
    async def status(cls, user_id: uuid.UUID) -> GitHubStatusPublic:
        """The sign-in as stored. GitHub is asked only while the coverage of a
        fresh sign-in was never read; failing that is not an error."""
        if not settings.GITHUB_APP_CLIENT_ID:
            return GitHubStatusPublic(enabled=False, state="signed_out")
        status = cls._stored(user_id)
        if status.state == "connected" and status.coverage_checked_at is None:
            await GitHubCoverageService.refresh_quietly(user_id)
            status = cls._stored(user_id)
        return status

    @classmethod
    async def check_again(cls, user_id: uuid.UUID) -> GitHubStatusPublic:
        """Read the installations again (at most every 10 s), then the status.

        A sign-in GitHub has ended shows in the status instead of failing.
        """
        require_enabled()
        try:
            await GitHubCoverageService.refresh(user_id)
        except (GitHubReconnectNeeded, GitHubSignInNeeded):
            pass
        return cls._stored(user_id)

    @staticmethod
    def _stored(user_id: uuid.UUID) -> GitHubStatusPublic:
        with core_db.create_session() as session:
            account = load_account(session, user_id)
            device = GitHubDeviceFlowService.live_flow(session, user_id)
        return GitHubStatusPublic(
            enabled=True,
            state=account.state if account else "signed_out",
            login=account.login if account else None,
            installations=[
                GitHubInstallationPublic(
                    owner=item.owner,
                    owner_type=item.owner_type,
                    repository_selection=item.selection,
                    manage_url=github_api.manage_url(item),
                )
                for item in (account.installations or () if account else ())
            ],
            install_url=github_api.install_url(),
            coverage_checked_at=account.coverage_checked_at if account else None,
            device=device,
        )

    @staticmethod
    def sign_out(user_id: uuid.UUID) -> None:
        """Forget the sign-in and any in progress. Database only.

        Works with GitHub switched off too. The app's access itself is revoked
        only on github.com: that call needs a client secret.
        """
        with core_db.create_session() as session:
            # The flow first, as a sign-in being stored locks it first.
            session.execute(delete(_flow).where(_flow.c.user_id == user_id))
            session.execute(delete(_account).where(_account.c.user_id == user_id))
            session.commit()
