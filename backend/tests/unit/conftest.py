"""
Unit test conftest — overrides the root conftest's DB-dependent fixtures
so that pure unit tests can run without a database connection.

Also sets up sys.path for importing from the env-template tree
(adapters, MCP bridge servers, etc.) so individual test files
don't need to repeat the path manipulation.
"""

import sys
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Path setup — env-template modules live outside the normal backend package.
# Add app_core_base to sys.path so imports like
#   from core.server.adapters.tool_name_registry import ...
# work without --noconftest or per-file sys.path hacks.
# ---------------------------------------------------------------------------

_APP_CORE_BASE = (
    Path(__file__).parents[2]
    / "app"
    / "env-templates"
    / "app_core_base"
)

if str(_APP_CORE_BASE) not in sys.path:
    sys.path.insert(0, str(_APP_CORE_BASE))


# ---------------------------------------------------------------------------
# Override root conftest's DB fixtures — unit tests don't need a database.
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session", autouse=True)
def setup_db():
    """No-op override: unit tests skip DB migrations and seeding."""
    yield


# ---------------------------------------------------------------------------
# HOME isolation — unit tests run on the developer's host. Code under test
# (e.g. AgentEnvService.update_ssh_keys) resolves ~/.ssh from HOME, so a test
# must never see the real home directory.
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def isolated_home(tmp_path_factory, monkeypatch):
    """Point HOME at a fresh per-test temp directory."""
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    yield home


# ---------------------------------------------------------------------------
# Env audit DB guard — the env audit writers open their own DB session, so a
# unit test that runs an audited lifecycle method would otherwise write real
# ``agent_env_action_log`` rows into whatever database the process can reach
# (the dev ``app`` DB inside the backend container).
# ---------------------------------------------------------------------------

_ENV_AUDIT_OWN_SESSION_MODULES = (
    "app.services.environments.env_audit.writer",
    "app.services.environments.env_audit.output_capture",
    "app.services.environments.env_audit.retention_scheduler",
)


class _EnvAuditCoreDbGuard:
    """Stand-in for ``app.core.db`` inside the env audit modules.

    ``create_session`` delegates to ``app.core.db.create_session`` only when a
    test has patched it (resolved at call time, so a test's own fake session
    still reaches the writer); the real factory is refused. Every other
    attribute is the real module's.
    """

    def __init__(self, real_db, real_factory):
        self._real_db = real_db
        self._real_factory = real_factory

    def create_session(self):
        factory = self._real_db.create_session
        if factory is self._real_factory:
            raise RuntimeError(
                "env audit: unit tests have no database (tests/unit/conftest.py)"
            )
        return factory()

    def __getattr__(self, name):
        return getattr(self._real_db, name)


@pytest.fixture(autouse=True)
def env_audit_no_db(monkeypatch):
    """Keep the env audit writers away from a real database.

    The guard sits at the DB boundary those modules use (their ``core_db``
    reference), not on ``EnvAuditWriter`` methods, because:

    - every writer method (and output capture / the retention purge) goes
      through it, including methods added later;
    - refusing a session takes the writer's designed failure path: it logs
      and returns ``None``, so ``open_operation`` yields no log id and the
      follow-up output capture never starts — the same outcome as the
      per-file ``open_operation -> None`` stub;
    - tests that assert on writer calls by patching ``EnvAuditWriter`` /
      ``operation.EnvAuditWriter`` are untouched, and tests that patch
      ``app.core.db.create_session`` with a fake session still drive the
      real writer, because the guard delegates to a patched factory.
    """
    import importlib

    from app.core import db as real_db

    guard = _EnvAuditCoreDbGuard(real_db, real_db.create_session)
    for module_name in _ENV_AUDIT_OWN_SESSION_MODULES:
        module = importlib.import_module(module_name)
        monkeypatch.setattr(module, "core_db", guard)
    yield
