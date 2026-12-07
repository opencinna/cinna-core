"""
Agent REST API per-user access-grant service (L2 scopes).

Owner-gated CRUD over ``agent_api_access_grant`` plus the two read paths the rest
of the feature needs:

- ``get_scope_catalog`` — the available-scope catalog the producer declared in
  ``policy.yaml`` (read from the cached, parsed policy ``scopes`` map). The
  "Access & Scopes" UI reads this to offer a typed picker. Graceful: an empty
  catalog when the producer has not declared any scopes.
- ``resolve_scopes_for_caller`` — the LIVE per-call lookup the proxy uses:
  ``effective_scopes(producer, owner)`` (plan D5). No grant ⇒ empty list ⇒ no
  scopes header injected.

Effective scopes are the caller's personal grant scopes followed by the scopes
of every user group the caller actively belongs to (groups ordered by
``lower(name)``), de-duplicated in order. An explicit empty personal grant does
not mask a scoped group: the group scopes still apply. Group grants live in
``agent_api_access_group_grant`` and have their own owner-gated CRUD here.

Ownership is checked via ``AgentApiService.resolve_agent_only`` (the same helper
the producer-preview routes use), which raises ``AgentApiNotFoundError`` (404,
no existence leak) for a non-owner / missing agent.

Grant create / update / delete each write a ``SecurityEvent`` (mirrors the MCP
connector ACL audit). The grant carries no secret — only scope names.
"""
import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from app.models import (
    Agent,
    AgentApiAccessGrant,
    AgentApiAccessGrantCreate,
    AgentApiAccessGrantUpdate,
    AgentApiAccessGroupGrant,
    AgentApiAccessGroupGrantCreate,
    AgentApiAccessGroupGrantUpdate,
    AgentApiScope,
    AgentApiScopeCatalog,
    SecurityEventCreate,
    User,
    UserGroup,
    UserGroupMember,
)
from app.models.agent_api.agent_api_token import AgentApiToken, AgentApiTokenKind
from app.models.events.security_event import (
    AGENT_API_GRANT_CREATED,
    AGENT_API_GRANT_DELETED,
    AGENT_API_GRANT_UPDATED,
)
from app.services.agent_api.agent_api_service import (
    AgentApiError,
    AgentApiService,
)
from app.services.events.security_event_service import SecurityEventService
from app.services.users.user_group_access import UserGroupAccess

logger = logging.getLogger(__name__)


class AgentApiGrantError(AgentApiError):
    """Grant-specific service error (reuses the agent-api status-code shape)."""


class AgentApiGrantService:
    """Owner-gated grant CRUD + scope catalog + live scope resolution."""

    # ------------------------------------------------------------------ #
    # Ownership                                                           #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _require_owner(
        session: Session,
        producer_agent_id: uuid.UUID,
        user_id: uuid.UUID,
        is_superuser: bool,
    ):
        """Resolve + ownership-check the producer agent (404 on non-owner)."""
        # resolve_agent_only raises AgentApiNotFoundError (404) when the agent is
        # missing OR the caller is not the owner (and not a superuser) — no leak.
        return AgentApiService.resolve_agent_only(
            session, producer_agent_id, user_id, is_superuser=is_superuser
        )

    # ------------------------------------------------------------------ #
    # CRUD                                                                #
    # ------------------------------------------------------------------ #

    @staticmethod
    def list_grants(
        session: Session,
        producer_agent_id: uuid.UUID,
        user_id: uuid.UUID,
        is_superuser: bool = False,
    ) -> list[AgentApiAccessGrant]:
        """List all grants for a producer agent (owner-gated)."""
        AgentApiGrantService._require_owner(
            session, producer_agent_id, user_id, is_superuser
        )
        return list(
            session.exec(
                select(AgentApiAccessGrant).where(
                    AgentApiAccessGrant.producer_agent_id == producer_agent_id
                )
            ).all()
        )

    @staticmethod
    async def create_grant(
        session: Session,
        producer_agent_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        data: AgentApiAccessGrantCreate,
        is_superuser: bool = False,
    ) -> AgentApiAccessGrant:
        """Create a grant for ``(producer, data.user_id)`` (owner-gated)."""
        AgentApiGrantService._require_owner(
            session, producer_agent_id, owner_user_id, is_superuser
        )

        # The granted user must exist (a grant to a phantom user is meaningless
        # and would never resolve at the proxy).
        if session.get(User, data.user_id) is None:
            raise AgentApiGrantError("Granted user not found", status_code=404)

        # One grant per (producer, user) — reject a duplicate explicitly (the DB
        # unique constraint backs this) so the caller gets a clean 409 not a 500.
        existing = session.exec(
            select(AgentApiAccessGrant).where(
                AgentApiAccessGrant.producer_agent_id == producer_agent_id,
                AgentApiAccessGrant.user_id == data.user_id,
            )
        ).first()
        if existing is not None:
            raise AgentApiGrantError(
                "A grant for this user already exists; edit it instead",
                status_code=409,
            )

        grant = AgentApiAccessGrant(
            producer_agent_id=producer_agent_id,
            user_id=data.user_id,
            scopes=sanitize_scopes(data.scopes),
            created_by=owner_user_id,
        )
        session.add(grant)
        try:
            session.commit()
        except IntegrityError as exc:
            # A concurrent create won the unique constraint.
            session.rollback()
            raise AgentApiGrantError(
                "A grant for this user already exists; edit it instead",
                status_code=409,
            ) from exc
        session.refresh(grant)

        await AgentApiGrantService._audit(
            session,
            actor_id=owner_user_id,
            event_type=AGENT_API_GRANT_CREATED,
            agent_id=producer_agent_id,
            grant=grant,
        )
        return grant

    @staticmethod
    async def upsert_grant(
        session: Session,
        producer_agent_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        subject_user_id: uuid.UUID,
        scopes: list[str] | None,
        is_superuser: bool = False,
    ) -> AgentApiAccessGrant:
        """Create or update the ``(producer, subject)`` grant (owner-gated).

        The idempotent sibling of ``create_grant``, needed because scopes are
        assigned from TWO places that address the same row (plan D5): the
        producer's Access & Scopes card and external-key minting. A key issued to
        a user who already has a grant must edit that grant, not 409 — the 409 in
        ``create_grant`` is right for the card (where a duplicate is a user
        mistake) and wrong here.

        ``scopes=None`` means "leave an existing grant's scopes alone" (and
        create an empty one if none exists), so minting a key without scopes
        never silently clears capability the owner assigned elsewhere.
        """
        AgentApiGrantService._require_owner(
            session, producer_agent_id, owner_user_id, is_superuser
        )
        if session.get(User, subject_user_id) is None:
            raise AgentApiGrantError("Granted user not found", status_code=404)

        grant = session.exec(
            select(AgentApiAccessGrant).where(
                AgentApiAccessGrant.producer_agent_id == producer_agent_id,
                AgentApiAccessGrant.user_id == subject_user_id,
            )
        ).first()

        if grant is None:
            grant = AgentApiAccessGrant(
                producer_agent_id=producer_agent_id,
                user_id=subject_user_id,
                scopes=sanitize_scopes(scopes),
                created_by=owner_user_id,
            )
            event_type = AGENT_API_GRANT_CREATED
        else:
            if scopes is None:
                # Nothing to write. Return the existing grant untouched rather
                # than bumping updated_at and auditing a change that never
                # happened.
                return grant
            grant.scopes = sanitize_scopes(scopes)
            grant.updated_at = datetime.now(UTC)
            event_type = AGENT_API_GRANT_UPDATED

        session.add(grant)
        session.commit()
        session.refresh(grant)

        await AgentApiGrantService._audit(
            session,
            actor_id=owner_user_id,
            event_type=event_type,
            agent_id=producer_agent_id,
            grant=grant,
        )
        return grant

    @staticmethod
    async def update_grant(
        session: Session,
        producer_agent_id: uuid.UUID,
        grant_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        data: AgentApiAccessGrantUpdate,
        is_superuser: bool = False,
    ) -> AgentApiAccessGrant:
        """Update a grant's scopes (owner-gated)."""
        AgentApiGrantService._require_owner(
            session, producer_agent_id, owner_user_id, is_superuser
        )
        grant = AgentApiGrantService._load_owned_grant(
            session, producer_agent_id, grant_id
        )

        if data.scopes is not None:
            grant.scopes = sanitize_scopes(data.scopes)
        grant.updated_at = datetime.now(UTC)
        session.add(grant)
        session.commit()
        session.refresh(grant)

        await AgentApiGrantService._audit(
            session,
            actor_id=owner_user_id,
            event_type=AGENT_API_GRANT_UPDATED,
            agent_id=producer_agent_id,
            grant=grant,
        )
        return grant

    @staticmethod
    async def delete_grant(
        session: Session,
        producer_agent_id: uuid.UUID,
        grant_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        is_superuser: bool = False,
    ) -> None:
        """Delete a grant (owner-gated). Takes effect on the next call."""
        AgentApiGrantService._require_owner(
            session, producer_agent_id, owner_user_id, is_superuser
        )
        grant = AgentApiGrantService._load_owned_grant(
            session, producer_agent_id, grant_id
        )

        # Capture identity for the audit before the row is gone.
        granted_user_id = grant.user_id
        scopes = list(grant.scopes or [])
        session.delete(grant)
        session.commit()

        await AgentApiGrantService._audit_raw(
            session,
            actor_id=owner_user_id,
            event_type=AGENT_API_GRANT_DELETED,
            agent_id=producer_agent_id,
            granted_user_id=granted_user_id,
            scopes=scopes,
            grant_id=grant_id,
        )

    @staticmethod
    def _load_owned_grant(
        session: Session,
        producer_agent_id: uuid.UUID,
        grant_id: uuid.UUID,
    ) -> AgentApiAccessGrant:
        """Load a grant, asserting it belongs to the producer agent (404 else)."""
        grant = session.get(AgentApiAccessGrant, grant_id)
        if grant is None or grant.producer_agent_id != producer_agent_id:
            raise AgentApiGrantError("Grant not found", status_code=404)
        return grant

    # ------------------------------------------------------------------ #
    # Group grant CRUD (scopes for a user group)                          #
    # ------------------------------------------------------------------ #

    @staticmethod
    def list_group_grants(
        session: Session,
        producer_agent_id: uuid.UUID,
        user_id: uuid.UUID,
        is_superuser: bool = False,
    ) -> list[AgentApiAccessGroupGrant]:
        """List the producer's group grants (owner-gated), by group name."""
        AgentApiGrantService._require_owner(
            session, producer_agent_id, user_id, is_superuser
        )
        return list(
            session.exec(
                select(AgentApiAccessGroupGrant)
                .join(UserGroup, col(UserGroup.id) == col(AgentApiAccessGroupGrant.group_id))
                .where(AgentApiAccessGroupGrant.producer_agent_id == producer_agent_id)
                .order_by(func.lower(UserGroup.name), col(AgentApiAccessGroupGrant.id))
            ).all()
        )

    @staticmethod
    async def create_group_grant(
        session: Session,
        producer_agent_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        data: AgentApiAccessGroupGrantCreate,
        is_superuser: bool = False,
    ) -> AgentApiAccessGroupGrant:
        """Create a grant for ``(producer, data.group_id)`` (owner-gated)."""
        AgentApiGrantService._require_owner(
            session, producer_agent_id, owner_user_id, is_superuser
        )
        if session.get(UserGroup, data.group_id) is None:
            raise AgentApiGrantError("User group not found", status_code=404)

        existing = session.exec(
            select(AgentApiAccessGroupGrant).where(
                AgentApiAccessGroupGrant.producer_agent_id == producer_agent_id,
                AgentApiAccessGroupGrant.group_id == data.group_id,
            )
        ).first()
        if existing is not None:
            raise AgentApiGrantError(
                "A grant for this group already exists; edit it instead",
                status_code=409,
            )

        grant = AgentApiAccessGroupGrant(
            producer_agent_id=producer_agent_id,
            group_id=data.group_id,
            scopes=sanitize_scopes(data.scopes),
            created_by=owner_user_id,
        )
        session.add(grant)
        try:
            session.commit()
        except IntegrityError as exc:
            # A concurrent create won the unique constraint.
            session.rollback()
            raise AgentApiGrantError(
                "A grant for this group already exists; edit it instead",
                status_code=409,
            ) from exc
        session.refresh(grant)

        await AgentApiGrantService._audit_group(
            session,
            actor_id=owner_user_id,
            event_type=AGENT_API_GRANT_CREATED,
            agent_id=producer_agent_id,
            granted_group_id=grant.group_id,
            scopes=list(grant.scopes or []),
            grant_id=grant.id,
        )
        return grant

    @staticmethod
    async def update_group_grant(
        session: Session,
        producer_agent_id: uuid.UUID,
        grant_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        data: AgentApiAccessGroupGrantUpdate,
        is_superuser: bool = False,
    ) -> AgentApiAccessGroupGrant:
        """Update a group grant's scopes (owner-gated)."""
        AgentApiGrantService._require_owner(
            session, producer_agent_id, owner_user_id, is_superuser
        )
        grant = AgentApiGrantService._load_owned_group_grant(
            session, producer_agent_id, grant_id
        )
        if data.scopes is not None:
            grant.scopes = sanitize_scopes(data.scopes)
        grant.updated_at = datetime.now(UTC)
        session.add(grant)
        session.commit()
        session.refresh(grant)

        await AgentApiGrantService._audit_group(
            session,
            actor_id=owner_user_id,
            event_type=AGENT_API_GRANT_UPDATED,
            agent_id=producer_agent_id,
            granted_group_id=grant.group_id,
            scopes=list(grant.scopes or []),
            grant_id=grant.id,
        )
        return grant

    @staticmethod
    async def delete_group_grant(
        session: Session,
        producer_agent_id: uuid.UUID,
        grant_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        is_superuser: bool = False,
    ) -> None:
        """Delete a group grant (owner-gated). Takes effect on the next call."""
        AgentApiGrantService._require_owner(
            session, producer_agent_id, owner_user_id, is_superuser
        )
        grant = AgentApiGrantService._load_owned_group_grant(
            session, producer_agent_id, grant_id
        )
        await AgentApiGrantService.remove_group_grant(
            session, grant, actor_id=owner_user_id
        )

    @staticmethod
    async def remove_group_grant(
        session: Session,
        grant: AgentApiAccessGroupGrant,
        actor_id: uuid.UUID,
    ) -> None:
        """Delete a loaded group grant and audit it. No ownership check: the
        caller has already authorised the actor (owner CRUD, or the superuser
        User Groups revoke)."""
        group_id = grant.group_id
        grant_id = grant.id
        producer_agent_id = grant.producer_agent_id
        scopes = list(grant.scopes or [])
        session.delete(grant)
        session.commit()

        await AgentApiGrantService._audit_group(
            session,
            actor_id=actor_id,
            event_type=AGENT_API_GRANT_DELETED,
            agent_id=producer_agent_id,
            granted_group_id=group_id,
            scopes=scopes,
            grant_id=grant_id,
        )

    @staticmethod
    def _load_owned_group_grant(
        session: Session,
        producer_agent_id: uuid.UUID,
        grant_id: uuid.UUID,
    ) -> AgentApiAccessGroupGrant:
        """Load a group grant, asserting it belongs to the producer (404 else)."""
        grant = session.get(AgentApiAccessGroupGrant, grant_id)
        if grant is None or grant.producer_agent_id != producer_agent_id:
            raise AgentApiGrantError("Grant not found", status_code=404)
        return grant

    # ------------------------------------------------------------------ #
    # Scope catalog (from the cached policy)                              #
    # ------------------------------------------------------------------ #

    @staticmethod
    def get_scope_catalog(
        session: Session,
        producer_agent_id: uuid.UUID,
        user_id: uuid.UUID,
        is_superuser: bool = False,
    ) -> AgentApiScopeCatalog:
        """Return the available-scope catalog from the producer's cached policy.

        Reads ``policy["scopes"]`` — the canonical, already-normalized catalog
        produced by ``AgentApiService.parse_policy`` (a list of
        ``{name, description, requires}``) — via ``get_effective_policy``. The UI
        picker only needs ``name`` + ``description``; the ``requires`` patterns
        are platform-internal (edge enforcement) and are not surfaced here.
        Graceful: an empty catalog when the producer declared no scopes.

        The producer authors scopes in ``policy.yaml`` in either the bare
        ``{name: description}`` form or the rich
        ``{name: {description, requires: [...]}}`` form — both are normalized at
        policy-parse time, so this reader is form-agnostic.
        """
        agent = AgentApiGrantService._require_owner(
            session, producer_agent_id, user_id, is_superuser
        )
        policy = AgentApiService.get_effective_policy(session, agent)
        return AgentApiScopeCatalog(
            scopes=_catalog_from_parsed_policy(policy.get("scopes"))
        )

    @staticmethod
    def declared_scope_names(session: Session, producer: Agent) -> list[str]:
        """Names of the scopes the producer's cached policy declares.

        No ownership check (callers already hold producer authority). An empty
        list when the policy declares none or is not harvested yet.
        """
        policy = AgentApiService.get_effective_policy(session, producer)
        return [
            scope.name for scope in _catalog_from_parsed_policy(policy.get("scopes"))
        ]

    # ------------------------------------------------------------------ #
    # Live per-call scope resolution (used by the proxy)                 #
    # ------------------------------------------------------------------ #

    @staticmethod
    def effective_scopes(
        session: Session,
        producer_agent_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> list[str]:
        """The caller's effective scopes on a producer, resolved live.

        Personal grant scopes first, then the scopes of every group the user
        belongs to while active, groups ordered by ``lower(name)``; de-duplicated
        with order kept. Raises on a DB error (callers decide the fallback).
        """
        personal = session.exec(
            select(AgentApiAccessGrant.scopes).where(
                AgentApiAccessGrant.producer_agent_id == producer_agent_id,
                AgentApiAccessGrant.user_id == user_id,
            )
        ).first()
        group_scopes = session.exec(
            select(AgentApiAccessGroupGrant.scopes)
            .join(UserGroup, col(UserGroup.id) == col(AgentApiAccessGroupGrant.group_id))
            .join(
                UserGroupMember,
                col(UserGroupMember.group_id) == col(AgentApiAccessGroupGrant.group_id),
            )
            .join(User, col(User.id) == col(UserGroupMember.user_id))
            .where(
                AgentApiAccessGroupGrant.producer_agent_id == producer_agent_id,
                UserGroupMember.user_id == user_id,
                User.is_active == True,  # noqa: E712
            )
            .order_by(func.lower(UserGroup.name), col(UserGroup.id))
        ).all()

        merged: list[str] = []
        seen: set[str] = set()
        for scopes in [personal or [], *group_scopes]:
            for scope in scopes or []:
                name = str(scope)
                if name not in seen:
                    seen.add(name)
                    merged.append(name)
        return merged

    @staticmethod
    def resolve_scopes_for_caller(
        session: Session,
        producer_agent_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        *,
        raise_on_error: bool = False,
    ) -> list[str]:
        """Resolve the caller's effective scopes LIVE for the proxy.

        Returns ``effective_scopes`` (personal ∪ active-group scopes), or an
        empty list when the caller holds neither (the producer then decides
        what an unscoped caller may do). Unless ``raise_on_error`` is set it
        never raises; a lookup failure degrades to no scopes.
        """
        # Broad-except swallow is safe here: this read runs at the proxy AFTER the
        # last commit on this session (update_last_activity) and before only the
        # adapter proxy call — no later commit depends on this session.
        try:
            return AgentApiGrantService.effective_scopes(
                session, producer_agent_id, owner_user_id
            )
        except Exception:
            if raise_on_error:
                raise
            logger.exception(
                "agent_api grant lookup failed for producer %s user %s; "
                "treating as no scopes",
                producer_agent_id,
                owner_user_id,
            )
            return []

    @staticmethod
    def connection_scopes(token: AgentApiToken | None) -> list[str]:
        """The owner-chosen scopes a CONNECTION token carries (``[]`` otherwise).

        External keys never carry scopes on the token: theirs live on the grant.
        """
        if token is None or token.kind != AgentApiTokenKind.CONNECTION.value:
            return []
        return [str(scope) for scope in (token.scopes or [])]

    @staticmethod
    def effective_scopes_for_call(
        session: Session,
        producer: Agent,
        token: AgentApiToken | None,
        caller_user_id: uuid.UUID | None,
        *,
        raise_on_error: bool = False,
    ) -> list[str]:
        """The single resolver for "which scopes does this call hold".

        ``grant ∪ connection``: the caller's own grant scopes first (only when a
        caller is identified AND identity applies to this call, the producer's
        switch / an external key), then the connection's scopes not already
        present. Connection scopes apply ALWAYS for a connection token, also
        with identity off and for anonymous callers: the producer owner set
        them deliberately. Used by the consumer proxy and the CLI C2 row; any
        future scope gate must call this. Never raises, unless
        ``raise_on_error`` asks for a failed grant lookup to surface.
        """
        scopes: list[str] = []
        if caller_user_id is not None and AgentApiService.resolve_identity_enabled(
            producer, token
        ):
            scopes = list(
                AgentApiGrantService.resolve_scopes_for_caller(
                    session, producer.id, caller_user_id, raise_on_error=raise_on_error
                )
            )
        seen = set(scopes)
        for name in AgentApiGrantService.connection_scopes(token):
            if name not in seen:
                seen.add(name)
                scopes.append(name)
        return scopes

    # ------------------------------------------------------------------ #
    # Public projection                                                  #
    # ------------------------------------------------------------------ #

    @staticmethod
    def to_public(session: Session, grant: AgentApiAccessGrant) -> dict:
        """Project a grant to its public dict, resolving the user for the picker."""
        user = session.get(User, grant.user_id)
        return {
            "id": grant.id,
            "producer_agent_id": grant.producer_agent_id,
            "user_id": grant.user_id,
            "scopes": list(grant.scopes or []),
            "user": (
                {"id": user.id, "email": user.email, "full_name": user.full_name}
                if user is not None
                else None
            ),
            "created_by": grant.created_by,
            "created_at": grant.created_at,
            "updated_at": grant.updated_at,
        }

    @staticmethod
    def group_to_public(
        session: Session,
        grant: AgentApiAccessGroupGrant,
        member_counts: dict[uuid.UUID, int] | None = None,
    ) -> dict:
        """Project a group grant to its public dict (group name + active
        member count). Pass ``member_counts`` to avoid a query per row."""
        group = session.get(UserGroup, grant.group_id)
        if member_counts is None:
            member_counts = UserGroupAccess.member_counts(session, [grant.group_id])
        return {
            "id": grant.id,
            "producer_agent_id": grant.producer_agent_id,
            "group_id": grant.group_id,
            "group": (
                {"id": group.id, "name": group.name} if group is not None else None
            ),
            "member_count": member_counts.get(grant.group_id, 0),
            "scopes": list(grant.scopes or []),
            "created_by": grant.created_by,
            "created_at": grant.created_at,
            "updated_at": grant.updated_at,
        }

    # ------------------------------------------------------------------ #
    # Audit                                                               #
    # ------------------------------------------------------------------ #

    @staticmethod
    async def _audit(
        session: Session,
        actor_id: uuid.UUID,
        event_type: str,
        agent_id: uuid.UUID,
        grant: AgentApiAccessGrant,
    ) -> None:
        await AgentApiGrantService._audit_raw(
            session,
            actor_id=actor_id,
            event_type=event_type,
            agent_id=agent_id,
            granted_user_id=grant.user_id,
            scopes=list(grant.scopes or []),
            grant_id=grant.id,
        )

    @staticmethod
    async def _audit_raw(
        session: Session,
        actor_id: uuid.UUID,
        event_type: str,
        agent_id: uuid.UUID,
        granted_user_id: uuid.UUID,
        scopes: list[str],
        grant_id: uuid.UUID,
    ) -> None:
        """Write a SecurityEvent for a grant change. Best-effort (never raises)."""
        try:
            await SecurityEventService.create_event(
                session=session,
                user_id=actor_id,
                data=SecurityEventCreate(
                    agent_id=agent_id,
                    event_type=event_type,
                    severity="medium",
                    details={
                        "grant_id": str(grant_id),
                        "granted_user_id": str(granted_user_id),
                        "scopes": scopes,
                    },
                ),
            )
        except Exception:
            logger.exception(
                "Failed to write SecurityEvent %s for agent_api grant %s",
                event_type,
                grant_id,
            )


    @staticmethod
    async def _audit_group(
        session: Session,
        actor_id: uuid.UUID,
        event_type: str,
        agent_id: uuid.UUID,
        granted_group_id: uuid.UUID,
        scopes: list[str],
        grant_id: uuid.UUID,
    ) -> None:
        """Write a SecurityEvent for a group grant change. Best-effort."""
        try:
            await SecurityEventService.create_event(
                session=session,
                user_id=actor_id,
                data=SecurityEventCreate(
                    agent_id=agent_id,
                    event_type=event_type,
                    severity="medium",
                    details={
                        "grant_id": str(grant_id),
                        "granted_group_id": str(granted_group_id),
                        "scopes": scopes,
                    },
                ),
            )
        except Exception:
            logger.exception(
                "Failed to write SecurityEvent %s for agent_api group grant %s",
                event_type,
                grant_id,
            )


def sanitize_scopes(scopes: list[str] | None) -> list[str]:
    """Normalize a grant's scope list to opaque, space-free, de-duplicated names.

    Scope names are transported in the space-separated ``X-Cinna-Caller-Scopes``
    header and split on whitespace by the producer SDK, so a name containing
    whitespace would be silently split into two. We enforce the "opaque token"
    invariant at the write boundary: trim each name, drop any that are empty or
    still contain inner whitespace, and de-duplicate while preserving order.
    """
    if not scopes:
        return []
    seen: set[str] = set()
    cleaned: list[str] = []
    for scope in scopes:
        if not isinstance(scope, str):
            continue
        name = scope.strip()
        # Reject names with inner whitespace (would be split by the header
        # encoding) and empties.
        if not name or any(ch.isspace() for ch in name):
            continue
        if name in seen:
            continue
        seen.add(name)
        cleaned.append(name)
    return cleaned


def _catalog_from_parsed_policy(scopes) -> list[AgentApiScope]:
    """Project the canonical parsed ``policy["scopes"]`` to the UI catalog model.

    ``scopes`` is the normalized list of ``{name, description, requires}`` dicts
    produced by ``AgentApiService.parse_policy``. We surface only ``name`` +
    ``description`` (the picker doesn't need the edge-enforcement patterns).
    Tolerant of None / unexpected shapes (returns what it can) — never raises.
    """
    if not isinstance(scopes, list):
        return []
    catalog: list[AgentApiScope] = []
    for entry in scopes:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        catalog.append(
            AgentApiScope(name=name.strip(), description=entry.get("description"))
        )
    return catalog
