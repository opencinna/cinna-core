"""Migration ``b3e8d41c7a92`` — ``oauth_app.default_service_uri``.

Plan: docs/plans/oauth_app_default_service_uri_plan.md §1 (D1, D2, D8), §3.
Every existing app gets a unique default derived from its endpoints (a clash
in creation order gets ``-2``), and every app-bound ``oauth2_app`` credential
whose slot is empty or a URL the app's ``match_uris`` cover is pointed at its
app's default. Anything else (a custom slot, an appless credential, another
credential type) is left alone.

The migration carries an inline copy of ``app.core.service_uri``; the last
test checks the two agree on the same inputs.

Scratch database of its own; see ``tests/migrations/README.md``.
"""
import importlib.util
import json
import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from app.core import service_uri as core
from app.core.config import settings

BEFORE = "d59cc8122bec"
AFTER = "b3e8d41c7a92"

SCRATCH_DB = "app_migration_oauth_app_default_service_uri_test"
MIGRATION_FILE = (
    Path(__file__).resolve().parents[2]
    / "app/alembic/versions/b3e8d41c7a92_oauth_app_default_service_uri.py"
)

USER = uuid.UUID("0000ffff-0000-0000-0000-0000000000d1")
ODOO = uuid.UUID("d7c12628-0000-0000-0000-000000000001")
ODOO_TWIN = uuid.UUID("d7c12628-0000-0000-0000-000000000002")
LOCAL_ONLY = uuid.UUID("d7c12628-0000-0000-0000-000000000003")
CRED_NULL_1 = uuid.UUID("c7ed0000-0000-0000-0000-000000000001")
CRED_NULL_2 = uuid.UUID("c7ed0000-0000-0000-0000-000000000002")
CRED_URL = uuid.UUID("c7ed0000-0000-0000-0000-000000000003")
CRED_CUSTOM = uuid.UUID("c7ed0000-0000-0000-0000-000000000004")
CRED_APPLESS = uuid.UUID("c7ed0000-0000-0000-0000-000000000005")
CRED_TOKEN = uuid.UUID("c7ed0000-0000-0000-0000-000000000006")
CRED_LOCAL = uuid.UUID("c7ed0000-0000-0000-0000-000000000007")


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
        conn.execute(text("DELETE FROM credential WHERE owner_id = :uid"), {"uid": USER})
        conn.execute(text("DELETE FROM oauth_app"))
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


def _scalar(engine, sql: str, **params):
    with engine.connect() as conn:
        return conn.execute(text(sql), params).scalar()


def _columns(engine, table: str) -> dict[str, str]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT column_name, is_nullable FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = :t"
            ),
            {"t": table},
        ).fetchall()
    return dict(rows)


def _indexes(engine, table: str) -> dict[str, str]:
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = :t"),
            {"t": table},
        ).fetchall()
    return dict(rows)


def _directory_version(engine) -> int:
    """The singleton's counter; creates the row when the scratch DB has none."""
    if _scalar(engine, "SELECT count(*) FROM server_config") == 0:
        _exec(
            engine,
            """
            INSERT INTO server_config (
                id, disclaimer_enabled, disclaimer_markdown,
                disclaimer_display_mode, disclaimer_version, updated_at
            ) VALUES (:id, false, '', 'once', 1, now())
            """,
            id=uuid.uuid4(),
        )
    return int(_scalar(engine, "SELECT max(addons_directory_version) FROM server_config"))


def _seed_app(engine, app_id, name, *, issuer, api_base_url, match_uris, created) -> None:
    _exec(
        engine,
        """
        INSERT INTO oauth_app (
            id, name, authorization_endpoint, token_endpoint, client_id,
            issuer, api_base_url, match_uris, created_at, updated_at
        ) VALUES (
            :id, :name, 'http://localhost:9066/oauth2/authorize',
            'http://localhost:9066/oauth2/token', 'client', :issuer, :api,
            CAST(:match AS jsonb), :created, :created
        )
        """,
        id=app_id, name=name, issuer=issuer, api=api_base_url,
        match=json.dumps(match_uris), created=created,
    )


def _seed_credential(engine, cred_id, *, cred_type, service_uri, app_id) -> None:
    _exec(
        engine,
        """
        INSERT INTO credential (
            id, name, type, encrypted_data, owner_id, service_uri, oauth_app_id
        ) VALUES (:id, :name, :type, 'not-a-real-envelope', :uid, :slot, :app)
        """,
        id=cred_id, name=f"cred-{cred_id.hex[-4:]}", type=cred_type, uid=USER,
        slot=service_uri, app=app_id,
    )


def _seed(engine) -> None:
    _exec(
        engine,
        """
        INSERT INTO "user" (
            id, email, is_active, is_superuser, task_sequence_counter, role,
            workspaces_enabled, two_factor_enabled, email_confirmed,
            conversation_style
        ) VALUES (
            :uid, 'oauth-default-uri-migration@example.com', true, false, 0,
            'agent-user', false, false, true, 'ai_default'
        )
        """,
        uid=USER,
    )
    # The local data the plan names (V1): only match_uris has a usable host.
    _seed_app(
        engine, ODOO, "Local Odoo (demo)",
        issuer=None,
        api_base_url="http://host.docker.internal:9066",
        match_uris=["http://host.docker.internal:9066", "https://do.showheroes.com"],
        created="2026-01-01T00:00:00Z",
    )
    # Created later, same host through its issuer → the suffixed value.
    _seed_app(
        engine, ODOO_TWIN, "Odoo twin",
        issuer="https://do.showheroes.com",
        api_base_url=None,
        match_uris=["https://do.showheroes.com"],
        created="2026-02-01T00:00:00Z",
    )
    _seed_app(
        engine, LOCAL_ONLY, "Local ERP (dev)",
        issuer="http://localhost:8069",
        api_base_url="http://127.0.0.1:8069",
        match_uris=["http://localhost:8069"],
        created="2026-03-01T00:00:00Z",
    )
    for cred_id, cred_type, slot, app_id in (
        (CRED_NULL_1, "OAUTH2_APP", None, ODOO),
        (CRED_NULL_2, "OAUTH2_APP", "", ODOO),
        (CRED_URL, "OAUTH2_APP", "https://do.showheroes.com", ODOO),
        (CRED_CUSTOM, "OAUTH2_APP", "https://unrelated.example.com", ODOO),
        (CRED_APPLESS, "OAUTH2_APP", None, None),
        (CRED_TOKEN, "API_TOKEN", None, None),
        (CRED_LOCAL, "OAUTH2_APP", "http://localhost:8069/api", LOCAL_ONLY),
    ):
        _seed_credential(engine, cred_id, cred_type=cred_type, service_uri=slot, app_id=app_id)


def _slot(engine, cred_id) -> str | None:
    return _scalar(engine, "SELECT service_uri FROM credential WHERE id = :id", id=cred_id)


def _default(engine, app_id) -> str:
    return _scalar(
        engine, "SELECT default_service_uri FROM oauth_app WHERE id = :id", id=app_id
    )


def test_upgrade_derives_defaults_and_points_credentials_at_them(scratch) -> None:
    """
    1. Local Odoo (only a match_uris host is usable) → com.showheroes.do; a
       later app on the same host → com.showheroes.do-2; an app with only
       localhost / IP URLs → local.<slug(name)>
    2. Local Odoo's credentials with a NULL, empty or covered URL slot → its
       default; a custom uncovered slot is untouched
    3. A localhost app's credential on a covered URL → that app's default
    4. An appless oauth2_app credential and an api_token credential are untouched
    5. The addons directory version is bumped once
    """
    _seed(scratch)
    version_before = _directory_version(scratch)
    assert "default_service_uri" not in _columns(scratch, "oauth_app")

    command.upgrade(_config(str(scratch.url.render_as_string(hide_password=False))), AFTER)

    # ── Phase 1: app defaults ─────────────────────────────────────────
    assert _default(scratch, ODOO) == "com.showheroes.do"
    assert _default(scratch, ODOO_TWIN) == "com.showheroes.do-2"
    assert _default(scratch, LOCAL_ONLY) == "local.local-erp-dev"

    # ── Phase 2–3: credential slots ───────────────────────────────────
    for cred_id in (CRED_NULL_1, CRED_NULL_2, CRED_URL):
        assert _slot(scratch, cred_id) == "com.showheroes.do", cred_id
    assert _slot(scratch, CRED_CUSTOM) == "https://unrelated.example.com"
    assert _slot(scratch, CRED_LOCAL) == "local.local-erp-dev"

    # ── Phase 4: untouched rows ───────────────────────────────────────
    assert _slot(scratch, CRED_APPLESS) is None
    assert _slot(scratch, CRED_TOKEN) is None

    # ── Phase 5: directory version ────────────────────────────────────
    assert _directory_version(scratch) == version_before + 1


def test_column_is_not_null_and_unique_and_downgrade_drops_it(scratch) -> None:
    """
    1. After upgrade the column is NOT NULL with a unique index
       ``uq_oauth_app_default_service_uri``: a duplicate value and a NULL are
       both refused
    2. Downgrade drops the column and the index; credential rewrites stay
    """
    _seed(scratch)
    url = str(scratch.url.render_as_string(hide_password=False))
    command.upgrade(_config(url), AFTER)

    # ── Phase 1: constraints ──────────────────────────────────────────
    assert _columns(scratch, "oauth_app")["default_service_uri"] == "NO"
    index = _indexes(scratch, "oauth_app")["uq_oauth_app_default_service_uri"]
    assert "UNIQUE" in index and "default_service_uri" in index
    with pytest.raises(IntegrityError):
        _exec(
            scratch,
            "UPDATE oauth_app SET default_service_uri = 'com.showheroes.do' WHERE id = :id",
            id=ODOO_TWIN,
        )
    with pytest.raises(IntegrityError):
        _exec(
            scratch,
            "UPDATE oauth_app SET default_service_uri = NULL WHERE id = :id",
            id=LOCAL_ONLY,
        )

    # ── Phase 2: downgrade ────────────────────────────────────────────
    command.downgrade(_config(url), BEFORE)
    assert "default_service_uri" not in _columns(scratch, "oauth_app")
    assert "uq_oauth_app_default_service_uri" not in _indexes(scratch, "oauth_app")
    assert _slot(scratch, CRED_NULL_1) == "com.showheroes.do"


def _migration_module():
    spec = importlib.util.spec_from_file_location("_mig_b3e8d41c7a92", MIGRATION_FILE)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("issuer", "api_base_url", "match_uris", "name"),
    [
        (None, "http://host.docker.internal:9066",
         ["http://host.docker.internal:9066", "https://do.showheroes.com"], "Local Odoo (demo)"),
        ("https://SSO.Example.com:8443/x", "https://api.example.org", [], "n"),
        (None, None, ["http://10.0.0.1", "https://[::1]", "a.localhost", "erp.example.net"], "n"),
        ("http://localhost", None, ["odoo.local", "bad_label.example.com"], "Local ERP (dev)"),
        (None, None, None, "(!!)"),
        (None, None, None, "x" * 60),
    ],
)
def test_inline_derivation_matches_the_app_helper(issuer, api_base_url, match_uris, name) -> None:
    """The migration's inline copy agrees with ``app.core.service_uri``."""
    mig = _migration_module()
    assert mig._derive_default_service_uri(
        issuer, api_base_url, match_uris, name
    ) == core.derive_default_service_uri(issuer, api_base_url, match_uris, name)
    for taken in (set(), {"com.x.y"}, {"com.x.y", "com.x.y-2"}):
        assert mig._with_clash_suffix("com.x.y", taken) == core.with_clash_suffix(
            "com.x.y", taken
        )
