"""Migration ``e4b9c2d7a6f1`` — ``ai_provider.chat_only`` and
``managed_ai_credential_membership.chat_only_override``.

The flag means "keys minted from now on are chat-only" (D4), so every Provider
that existed before it must come out ``false``: those Providers minted
full-access keys and keep minting what they always minted. The *create*
default of ``true`` is the service's (covered in
``tests/api/ai_credentials/admin_ai_providers_chat_only_test.py``), never the
column's. A migration that defaulted existing rows to ``true`` would flip
every existing OpenAI Provider to the scoped sequence silently.

Scratch database of its own; see ``tests/migrations/README.md``.
"""
import uuid

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

from app.core.config import settings

BEFORE = "d8a2f6c4e1b7"
AFTER = "e4b9c2d7a6f1"

SCRATCH_DB = "app_migration_ai_provider_chat_only_test"

USER = uuid.UUID("0000ffff-0000-0000-0000-0000000000c1")
PROVIDER = uuid.UUID("c0c00000-0000-0000-0000-000000000001")
CREDENTIAL = uuid.UUID("c0c01111-0000-0000-0000-000000000001")
MEMBERSHIP = uuid.UUID("c0c02222-0000-0000-0000-000000000001")


def _config(url: str) -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


@pytest.fixture(scope="module")
def scratch_url() -> str:
    base = str(settings.TEST_SQLALCHEMY_DATABASE_URI).rsplit("/", 1)[0]
    admin = create_engine(f"{base}/postgres", isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{SCRATCH_DB}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{SCRATCH_DB}"'))
    url = f"{base}/{SCRATCH_DB}"
    command.upgrade(_config(url), BEFORE)
    yield url
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{SCRATCH_DB}" WITH (FORCE)'))
    admin.dispose()


@pytest.fixture()
def scratch(scratch_url: str):
    """An engine on the scratch database, emptied and reset to ``BEFORE``."""
    engine = create_engine(scratch_url)
    yield engine
    with engine.begin() as conn:
        for table in (
            "managed_ai_credential_membership",
            "managed_ai_credential",
            "ai_provider",
        ):
            conn.execute(text(f"DELETE FROM {table}"))
        conn.execute(text('DELETE FROM "user" WHERE id = :uid'), {"uid": USER})
        current = conn.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one()
    engine.dispose()
    if current != BEFORE:
        command.downgrade(_config(scratch_url), BEFORE)


def _exec(engine, sql: str, **params) -> None:
    with engine.begin() as conn:
        conn.execute(text(sql), params)


def _rows(engine, sql: str, **params) -> list[tuple]:
    with engine.connect() as conn:
        return [tuple(row) for row in conn.execute(text(sql), params).fetchall()]


def _columns(engine, table: str) -> set[str]:
    return {
        row[0]
        for row in _rows(
            engine,
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = :t",
            t=table,
        )
    }


def _seed(engine) -> None:
    """One minted OpenAI Provider, its credential and one provisioned member."""
    _exec(
        engine,
        """
        INSERT INTO "user" (
            id, email, is_active, is_superuser, task_sequence_counter, role,
            workspaces_enabled, two_factor_enabled, email_confirmed,
            conversation_style
        ) VALUES (
            :uid, 'chat-only-migration@example.com', true, false, 0,
            'agent-user', false, false, true, 'ai_default'
        )
        """,
        uid=USER,
    )
    _exec(
        engine,
        """
        INSERT INTO ai_provider (
            id, name, provider_type, kind, encrypted_secret, config,
            created_at, updated_at
        ) VALUES (
            :id, 'Existing org', 'openai', 'minted', 'not-a-real-envelope',
            '{"project_id": "proj_existing"}', now(), now()
        )
        """,
        id=PROVIDER,
    )
    _exec(
        engine,
        """
        INSERT INTO managed_ai_credential (
            id, name, type, provider_id, created_at, updated_at
        ) VALUES (:id, 'Existing org', 'openai', :pid, now(), now())
        """,
        id=CREDENTIAL,
        pid=PROVIDER,
    )
    _exec(
        engine,
        """
        INSERT INTO managed_ai_credential_membership (
            id, managed_credential_id, user_id, status, external_key_ref,
            created_at, updated_at
        ) VALUES (
            :id, :cid, :uid, 'provisioned',
            '{"project_id": "proj_existing", "service_account_id": "svc_old",
              "scopes_requested": [], "scopes_granted": null}',
            now(), now()
        )
        """,
        id=MEMBERSHIP,
        cid=CREDENTIAL,
        uid=USER,
    )


def test_existing_rows_keep_minting_full_access_keys_and_downgrade_drops_both(
    scratch, scratch_url
):
    """
    1. Seed a Provider and a membership at the revision before.
    2. Upgrade → the Provider reads ``chat_only = false`` (not the service's
       create default), the membership ``chat_only_override IS NULL``, and the
       existing ref is untouched.
    3. A row inserted after the upgrade without the column gets ``false`` too
       (server default, NOT NULL).
    4. Downgrade → both columns are gone and the data survives.
    """
    # ── Phase 1: Seed at BEFORE ───────────────────────────────────────────
    assert "chat_only" not in _columns(scratch, "ai_provider")
    assert "chat_only_override" not in _columns(
        scratch, "managed_ai_credential_membership"
    )
    _seed(scratch)

    # ── Phase 2: Upgrade ──────────────────────────────────────────────────
    command.upgrade(_config(scratch_url), AFTER)
    assert _rows(
        scratch, "SELECT chat_only FROM ai_provider WHERE id = :id", id=PROVIDER
    ) == [(False,)]
    assert _rows(
        scratch,
        "SELECT chat_only_override, status, external_key_ref::text "
        "FROM managed_ai_credential_membership WHERE id = :id",
        id=MEMBERSHIP,
    )[0][:2] == (None, "provisioned")
    ref = _rows(
        scratch,
        "SELECT external_key_ref->>'service_account_id' "
        "FROM managed_ai_credential_membership WHERE id = :id",
        id=MEMBERSHIP,
    )
    assert ref == [("svc_old",)]

    # ── Phase 3: Server default for a row that omits the column ──────────
    second = uuid.uuid4()
    _exec(
        scratch,
        """
        INSERT INTO ai_provider (
            id, name, provider_type, kind, encrypted_secret, created_at,
            updated_at
        ) VALUES (:id, 'Later org', 'openai', 'fixed_key', 'x', now(), now())
        """,
        id=second,
    )
    assert _rows(
        scratch, "SELECT chat_only FROM ai_provider WHERE id = :id", id=second
    ) == [(False,)]
    nullable = _rows(
        scratch,
        "SELECT is_nullable FROM information_schema.columns "
        "WHERE table_name = 'ai_provider' AND column_name = 'chat_only'",
    )
    assert nullable == [("NO",)]

    # ── Phase 4: Downgrade ────────────────────────────────────────────────
    command.downgrade(_config(scratch_url), BEFORE)
    assert "chat_only" not in _columns(scratch, "ai_provider")
    assert "chat_only_override" not in _columns(
        scratch, "managed_ai_credential_membership"
    )
    assert _rows(
        scratch,
        "SELECT status FROM managed_ai_credential_membership WHERE id = :id",
        id=MEMBERSHIP,
    ) == [("provisioned",)]
    assert len(_rows(scratch, "SELECT id FROM ai_provider")) == 2
