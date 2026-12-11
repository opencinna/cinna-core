"""``a5c1e07b94d3`` run gate: which agents start closed, and the downgrade.

The app code that uses the two columns is covered by tests/unit/test_run_gate.py
and tests/api/agents/sessions/run_gate_test.py; this is the backfill, on a
scratch database of its own.
"""
import uuid
from collections.abc import Iterator

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.engine import make_url

from app.core.config import settings

BEFORE = "b3e8d41c7a92"
AFTER = "a5c1e07b94d3"


@pytest.fixture(scope="session", autouse=True)
def setup_db() -> None:
    """Override root setup: this module neither migrates nor seeds app_test."""


def _config(url: str) -> Config:
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return config


@pytest.fixture
def scratch() -> Iterator[tuple[Engine, str]]:
    """Fresh database at the revision before, dropped even on failure."""
    base = make_url(str(settings.TEST_SQLALCHEMY_DATABASE_URI))
    name = f"app_migration_{AFTER}_{uuid.uuid4().hex[:10]}"
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    url = base.set(database=name).render_as_string(hide_password=False)
    engine = create_engine(url)
    created = False
    try:
        with admin.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{name}"'))
            created = True
        # Two steps: ``b3e8d41c7a92`` reads an enum value that ``34f5d0a694f6``
        # adds, which Postgres refuses inside one transaction.
        command.upgrade(_config(url), "d59cc8122bec")
        command.upgrade(_config(url), BEFORE)
        yield engine, url
    finally:
        engine.dispose()
        if created:
            with admin.connect() as connection:
                connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


def _filler(column: sa.Column) -> object:
    """A value for a required column the test has no opinion on."""
    kind = column.type
    if isinstance(kind, sa.Uuid):
        return uuid.uuid4()
    if isinstance(kind, sa.Boolean):
        return False
    if isinstance(kind, sa.Integer | sa.Numeric):
        return 0
    if isinstance(kind, sa.DateTime):
        return sa.func.now()
    if isinstance(kind, sa.JSON):
        return {}
    if isinstance(kind, sa.String):
        return uuid.uuid4().hex[: kind.length or 32]
    raise AssertionError(f"no filler for {column} ({kind})")


class Seed:
    """Raw rows with every other required column filled in; foreign keys off."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.metadata = sa.MetaData()

    def row(self, table: str, **values: object) -> uuid.UUID:
        reflected = sa.Table(table, self.metadata, autoload_with=self.engine)
        for column in reflected.columns:
            if column.name == "id":
                values.setdefault("id", uuid.uuid4())
            elif not column.nullable and column.server_default is None:
                values.setdefault(column.name, _filler(column))
        with self.engine.begin() as connection:
            connection.execute(text("SET LOCAL session_replication_role = replica"))
            connection.execute(reflected.insert().values(**values))
        return values["id"]

    def agent(self, **values: object) -> tuple[uuid.UUID, uuid.UUID]:
        owner = uuid.uuid4()
        return self.row("agent", owner_id=owner, **{"agent_api_enabled": False, **values}), owner


def _seed_agents(seed: Seed) -> tuple[dict[str, uuid.UUID], dict[str, uuid.UUID]]:
    """One agent per sign of other people's use, and the agents without any."""
    used: dict[str, uuid.UUID] = {}
    private: dict[str, uuid.UUID] = {}

    used["agent REST API on"], _ = seed.agent(agent_api_enabled=True)

    agent, _ = seed.agent()
    seed.row("session", agent_id=agent, user_id=uuid.uuid4())
    used["another user's session"] = agent

    for column in (
        "guest_share_id", "webapp_share_id", "access_token_id",
        "mcp_connector_id", "identity_caller_id", "caller_id",
    ):
        agent, owner = seed.agent()
        seed.row("session", agent_id=agent, user_id=owner, **{column: uuid.uuid4()})
        used[f"session.{column}"] = agent

    for kind in (
        "a2a", "app_mcp", "identity_mcp", "mcp", "acp", "webhook", "email",
        "channel_google_chat", "channel_email",
    ):
        agent, owner = seed.agent()
        seed.row("session", agent_id=agent, user_id=owner, integration_type=kind)
        used[f"session of type {kind}"] = agent

    for table in (
        "agent_guest_share", "agent_webapp_share", "agent_access_tokens",
        "mcp_connector", "agent_webhook",
    ):
        agent, _ = seed.agent()
        seed.row(table, agent_id=agent)
        used[table] = agent

    agent, owner = seed.agent()
    task = seed.row("input_task", selected_agent_id=agent, owner_id=owner)
    seed.row("task_trigger", task_id=task, type="webhook")
    used["webhook task trigger"] = agent

    private["never used"], _ = seed.agent()
    for kind in (None, "external", "schedule", "task", "channelXlookalike"):
        agent, owner = seed.agent()
        seed.row("session", agent_id=agent, user_id=owner, integration_type=kind)
        private[f"owner's own session of type {kind}"] = agent
    agent, owner = seed.agent()
    task = seed.row("input_task", selected_agent_id=agent, owner_id=owner)
    seed.row("task_trigger", task_id=task, type="schedule")
    seed.row("task_trigger", task_id=task, type="exact_date")
    private["time triggers"] = agent
    return used, private


def test_run_gate_backfill_and_downgrade(scratch: tuple[Engine, str]) -> None:
    """
    1. Every agent with a sign of other people's use starts closed; no other.
    2. No message claims a user.
    3. Downgrade drops both columns and nothing else.
    """
    engine, url = scratch
    seed = Seed(engine)
    used, private = _seed_agents(seed)
    agent, owner = seed.agent()
    chat = seed.row("session", agent_id=agent, user_id=owner)
    message = seed.row("message", session_id=chat, role="user", content="kept")

    # ── Phase 1: upgrade ──────────────────────────────────────────────
    command.upgrade(_config(url), AFTER)
    with engine.connect() as connection:
        closed = set(connection.scalars(
            text("SELECT id FROM agent WHERE outsider_ran_at IS NOT NULL")
        ))
    assert [sign for sign, agent_id in used.items() if agent_id not in closed] == []
    assert [sign for sign, agent_id in private.items() if agent_id in closed] == []
    assert closed == set(used.values())

    # ── Phase 2: no stamps ────────────────────────────────────────────
    with engine.connect() as connection:
        stamps = connection.execute(text("SELECT id, acting_user_id FROM message")).all()
    assert [tuple(row) for row in stamps] == [(message, None)]
    columns = {c["name"]: c for c in inspect(engine).get_columns("agent")}
    assert columns["outsider_ran_at"]["type"].timezone is True

    # ── Phase 3: downgrade ────────────────────────────────────────────
    command.downgrade(_config(url), BEFORE)
    inspector = inspect(engine)
    assert "outsider_ran_at" not in {c["name"] for c in inspector.get_columns("agent")}
    assert "acting_user_id" not in {c["name"] for c in inspector.get_columns("message")}
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM agent")) == (
            len(used) + len(private) + 1
        )
        assert connection.scalar(text("SELECT content FROM message")) == "kept"
