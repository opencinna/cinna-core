"""Digest topic hooks for the ``improvement_requests`` notification type.

The notification catalog imports this module at load time, so it may import
only ``app.models.*``, ``app.core.config`` and ``notification_catalog_types``.
Service code (``display_name_for_user``) is imported inside function bodies.

Privacy: only ``comment`` and ``context["api_request"]["title"]`` are read from
a request. ``snapshot``, the rest of ``context`` and any transcript content are
never touched.

Hooks run inside the digest sweep's session and must not commit.
"""

import re
import uuid
from collections import defaultdict

from sqlmodel import Session as DBSession
from sqlmodel import select

from app.core.config import settings
from app.models.agents.agent import Agent
from app.models.improvement.agent_improvement_request import (
    IMPROVEMENT_KIND_AGENT_API,
    IMPROVEMENT_STATUS_NEW,
    AgentImprovementRequest,
)
from app.models.notifications.pending_notification import PendingNotification
from app.models.users.user import User
from app.services.notifications.notification_catalog_types import (
    DigestGroup,
    DigestItem,
    DigestSection,
)

MAX_TITLE_CHARS = 120
MAX_COMMENT_EXCERPT_CHARS = 280
LINK_LABEL = "Open Improvement Requests"

_WHITESPACE = re.compile(r"\s+")


def _load_requests(
    db: DBSession, rows: list[PendingNotification]
) -> dict[uuid.UUID, AgentImprovementRequest]:
    ids = {row.subject_id for row in rows if row.subject_id is not None}
    if not ids:
        return {}
    requests = db.exec(
        select(AgentImprovementRequest).where(
            AgentImprovementRequest.id.in_(ids)  # type: ignore[attr-defined]
        )
    ).all()
    return {r.id: r for r in requests}


def _is_relevant(
    row: PendingNotification, request: AgentImprovementRequest | None
) -> bool:
    return (
        request is not None
        and request.status == IMPROVEMENT_STATUS_NEW
        and request.owner_user_id == row.user_id
        and request.requester_user_id != request.owner_user_id
    )


def filter_relevant(
    db: DBSession, rows: list[PendingNotification]
) -> list[PendingNotification]:
    """Keep rows whose request still exists, is still new, and is external."""
    requests = _load_requests(db, rows)
    return [
        row
        for row in rows
        if row.subject_id is not None
        and _is_relevant(row, requests.get(row.subject_id))
    ]


def _truncate(text: str, limit: int) -> str:
    collapsed = _WHITESPACE.sub(" ", text).strip()
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


def _secondary(request: AgentImprovementRequest) -> str:
    if request.kind == IMPROVEMENT_KIND_AGENT_API:
        api_request = (request.context or {}).get("api_request") or {}
        title = api_request.get("title") if isinstance(api_request, dict) else None
        if isinstance(title, str) and title.strip():
            return f"API capability request: {_truncate(title, MAX_TITLE_CHARS)}"
        return "API capability request"
    return "Shared a session"


def _body(request: AgentImprovementRequest) -> str | None:
    if not request.comment or not request.comment.strip():
        return None
    return _truncate(request.comment, MAX_COMMENT_EXCERPT_CHARS)


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def render_section(db: DBSession, rows: list[PendingNotification]) -> DigestSection:
    """One group per target agent (by name), items by request creation time."""
    from app.services.improvement.improvement_request_service import (
        display_name_for_user,
    )

    requests = list(_load_requests(db, rows).values())

    agent_ids = {r.target_agent_id for r in requests}
    agents_by_id: dict[uuid.UUID, Agent] = {}
    if agent_ids:
        agents_by_id = {
            a.id: a
            for a in db.exec(
                select(Agent).where(Agent.id.in_(agent_ids))  # type: ignore[attr-defined]
            ).all()
        }

    requester_ids = {r.requester_user_id for r in requests}
    users_by_id: dict[uuid.UUID, User] = {}
    if requester_ids:
        users_by_id = {
            u.id: u
            for u in db.exec(
                select(User).where(User.id.in_(requester_ids))  # type: ignore[attr-defined]
            ).all()
        }

    by_agent: dict[uuid.UUID, list[AgentImprovementRequest]] = defaultdict(list)
    for request in requests:
        if request.target_agent_id in agents_by_id:
            by_agent[request.target_agent_id].append(request)

    groups: list[DigestGroup] = []
    item_count = 0
    for agent in sorted(
        (agents_by_id[aid] for aid in by_agent), key=lambda a: (a.name or "").lower()
    ):
        agent_requests = sorted(by_agent[agent.id], key=lambda r: r.created_at)
        items = [
            DigestItem(
                primary=display_name_for_user(users_by_id.get(r.requester_user_id))
                or "Someone",
                secondary=_secondary(r),
                body=_body(r),
            )
            for r in agent_requests
        ]
        item_count += len(items)
        groups.append(
            DigestGroup(
                heading=agent.name,
                link=f"{settings.FRONTEND_HOST}/agent/{agent.id}#configuration",
                link_label=LINK_LABEL,
                items=items,
            )
        )

    return DigestSection(
        title="Improvement requests",
        summary=(
            f"{_plural(item_count, 'new improvement request')} across "
            f"{_plural(len(groups), 'agent')}"
        ),
        item_count=item_count,
        groups=groups,
    )


def subject(n: int) -> str:
    """Subject used when improvement requests are the digest's only section."""
    return f"{settings.PROJECT_NAME} — {_plural(n, 'new improvement request')}"
