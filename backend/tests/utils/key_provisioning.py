"""Driving the key-provisioning converge pass from a test.

RULE-1 EXEMPTION, DOCUMENTED
---------------------------
Same shape as ``tests/utils/account_provisioning.py``: this reaches a seam below
HTTP, so it lives in one named module rather than being re-derived in every test
file that needs it.

The seam is not an accident of testing. The converge pass is driven by a
scheduler, and the scheduler never runs under pytest (``app/main.py`` gates every
one of them on ``settings.TESTING``, for good reason — a job firing mid-run would
mutate the dev database from inside a test). So ``converge(session)`` taking a
session and being directly awaitable **is** the test surface, deliberately, and a
converge only reachable through its scheduler would be a converge nobody could
test.
"""
from __future__ import annotations

import asyncio

from sqlmodel import Session

from app.services.credentials.key_provisioning_service import (
    ConvergeReport,
    key_provisioning_service,
)

__all__ = [
    "ConvergeReport",
    "claim_membership_twice",
    "converge_keys",
    "make_membership_due",
    "mark_membership_minting",
    "membership_id_for",
    "overwrite_external_key_ref",
]


def converge_keys(db: Session, *, limit: int | None = None) -> ConvergeReport:
    """Run one converge pass against the test session, synchronously.

    ``asyncio.run`` from the test thread, the same way the background-task
    collector drains what it captured. The pass must run inside whatever provider
    stub the test installed, so call it inside that block.
    """
    return asyncio.run(key_provisioning_service.converge(db, limit=limit))


def make_membership_due(db: Session, user_id) -> None:
    """Clear one membership's backoff so the next converge pass picks it up.

    The alternative is a test that sleeps out a real backoff, or one that reaches
    into the service to shorten its own constants — the second of which would
    stop the test from exercising the constants that actually ship.

    Only the scheduled time is cleared. The attempt counter, the status, the
    stored provider handles and everything else stay exactly as the code left
    them, so what the next pass sees is the real row, mid-backoff, and not a row
    this helper reset.
    """
    from sqlmodel import select

    from app.models.credentials.managed_ai_credential_membership import (
        ManagedAICredentialMembership,
    )

    membership = db.exec(
        select(ManagedAICredentialMembership).where(
            ManagedAICredentialMembership.user_id == user_id
        )
    ).first()
    assert membership is not None, f"no membership row for user {user_id}"
    membership.next_attempt_at = None
    db.add(membership)
    db.commit()


def mark_membership_minting(db: Session, user_id, *, stale: bool = False) -> None:
    """Put one membership into the ``minting`` state, as a claimed row looks.

    Reproduces the exact window a converge pass occupies while it is inside a
    provider call: the row is claimed and committed, and the mint has not
    returned. Simulating it is the only way to test what a *concurrent* admin
    action does to that row — a real overlap would need two sessions racing a
    network call.

    ``stale=True`` ages the claim past
    ``KeyProvisioningService.MINTING_STALE_AFTER`` — an attempt that died
    mid-mint, which converge may re-claim. Without it the row is a *live*
    claim, and converge leaves it alone.
    """
    from datetime import UTC, datetime, timedelta

    from sqlmodel import select

    from app.models.credentials.managed_ai_credential_membership import (
        ManagedAICredentialMembership,
        MembershipProvisioningStatus,
    )

    membership = db.exec(
        select(ManagedAICredentialMembership).where(
            ManagedAICredentialMembership.user_id == user_id
        )
    ).first()
    assert membership is not None, f"no membership row for user {user_id}"
    membership.status = MembershipProvisioningStatus.MINTING.value
    membership.provision_attempts = 1
    now = datetime.now(UTC)
    membership.updated_at = (
        now
        - key_provisioning_service.MINTING_STALE_AFTER
        - timedelta(minutes=1)
        if stale
        else now
    )
    db.add(membership)
    db.commit()


def claim_membership_twice(db: Session, user_id) -> tuple[bool, bool]:
    """Take the same row's mint claim twice; return whether each one won.

    The claim is a compare-and-set (plan decision P-3) and is what keeps an
    admin verb's immediate mint and the converge pass from both minting one
    row. Two real attempts racing would need two sessions and a network call
    to land inside; the CAS itself is the unit that decides, so it is driven
    directly here. The row is left ``minting``.
    """
    from sqlmodel import select

    from app.models.credentials.managed_ai_credential import ManagedAICredential
    from app.models.credentials.managed_ai_credential_membership import (
        ManagedAICredentialMembership,
    )

    membership = db.exec(
        select(ManagedAICredentialMembership).where(
            ManagedAICredentialMembership.user_id == user_id
        )
    ).first()
    assert membership is not None, f"no membership row for user {user_id}"
    parent = db.get(ManagedAICredential, membership.managed_credential_id)
    first = key_provisioning_service._claim(db, membership, parent)
    second = key_provisioning_service._claim(db, membership, parent)
    return first is not None, second is not None


def membership_id_for(db: Session, user_id, parent_id=None) -> str:
    """The membership row's id, as a string.

    Two things address a membership directly and neither can reach it through
    the API: the provider-side key name is postfixed with this id, and every
    per-key verb (`/admin/ai-credentials/keys/{membership_id}/…`) takes one. It
    is not on any record projection — the admin member list publishes the
    *user*, which is the question that surface answers — so tests read it here
    rather than a field being invented for them.

    ``parent_id`` disambiguates a user who is a member of more than one record;
    without it the lookup asserts there is exactly one.
    """
    from sqlmodel import select

    from app.models.credentials.managed_ai_credential_membership import (
        ManagedAICredentialMembership,
    )

    statement = select(ManagedAICredentialMembership).where(
        ManagedAICredentialMembership.user_id == user_id
    )
    if parent_id is not None:
        statement = statement.where(
            ManagedAICredentialMembership.managed_credential_id == parent_id
        )
    rows = db.exec(statement).all()
    assert rows, f"no membership row for user {user_id}"
    assert len(rows) == 1, (
        f"user {user_id} is a member of {len(rows)} records; pass parent_id"
    )
    return str(rows[0].id)


def overwrite_external_key_ref(db: Session, user_id, ref: dict | None) -> None:
    """Replace one membership's stored provider ref, as an older row carries it.

    Refs written before ``access`` existed (``{project_id, service_account_id,
    api_key_id, scopes_requested: [], scopes_granted: null}``) cannot be
    produced through the API any more — every mint now records ``access`` — so
    the legacy read rule (``ai_providers.base.key_access``) is only reachable
    by putting such a ref back. Nothing else on the row is touched.
    """
    from sqlmodel import select

    from app.models.credentials.managed_ai_credential_membership import (
        ManagedAICredentialMembership,
    )

    membership = db.exec(
        select(ManagedAICredentialMembership).where(
            ManagedAICredentialMembership.user_id == user_id
        )
    ).first()
    assert membership is not None, f"no membership row for user {user_id}"
    membership.external_key_ref = ref
    db.add(membership)
    db.commit()
