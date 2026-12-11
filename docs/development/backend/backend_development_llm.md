---
feature: backend_patterns
domain: development
one_liner: "Reference for backend development patterns: SQLModel models, routes, services, CRUD, and migrations."
docs:
  development guidelines: ../development_guidelines_llm.md
  debug docker sigkill: debug_docker_sigkill_events.md
primary_label: reference
---
# Backend Development - LLM Quick Reference

## Project Structure
- **Models**: `backend/app/models/` (organized by domain subfolder, e.g., `models/agents/agent.py`, `models/users/user.py`)
- **Routes**: `backend/app/api/routes/` (one file per domain)
- **Services**: `backend/app/services/` (organized by domain subfolder, e.g., `services/agents/agent_service.py`, `services/environments/environment_service.py`)
- **Migrations**: `backend/app/alembic/versions/`

## Database Models (SQLModel)
```python
# backend/app/models/agents/agent.py

# Base schema (shared properties)
class AgentBase(SQLModel):
    name: str = Field(min_length=1, max_length=255)

# Database table (table=True is REQUIRED)
class Agent(AgentBase, table=True):
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    owner_id: uuid.UUID = Field(foreign_key="user.id", ondelete="CASCADE")
    ui_color_preset: str | None = Field(default="slate")  # nullable with default
    created_at: datetime = Field(default_factory=datetime.utcnow)

# API response model (no table=True)
class AgentPublic(SQLModel):
    id: uuid.UUID
    name: str
    ui_color_preset: str | None
    created_at: datetime

# Update model (all fields optional)
class AgentUpdate(SQLModel):
    name: str | None = None
    ui_color_preset: str | None = None
```

## Database Migrations (Alembic)

### ALWAYS activate venv first:
```bash
cd backend
source .venv/bin/activate
```

### Generate migration:
```bash
alembic revision --autogenerate -m "add ui_color_preset to agent"
```

### Review & edit migration file:
- Located in `backend/app/alembic/versions/`
- Add data migrations if needed (e.g., set defaults for existing rows)
- **Drop anything the diff did not ask for** — see the standing false positive below
```python
def upgrade():
    op.add_column('agent', sa.Column('ui_color_preset', sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    # Set default for existing rows
    op.execute("UPDATE agent SET ui_color_preset = 'slate' WHERE ui_color_preset IS NULL")
```

### Standing autogenerate false positive: `cli_device_login_request`

**Every** `--autogenerate` run, whatever you changed, re-proposes three
`alter_column` statements on `cli_device_login_request` (`created_at`,
`expires_at`, `consumed_at`) that strip `timezone=True`. **Delete them from
the generated file, every time.**

They are pre-existing model/DB drift in which the **model is wrong and the
database is right**: `backend/app/models/cli/cli_device_login.py` declares
bare `datetime`, which SQLModel maps to `DateTime()` without a timezone,
while migration `c70a14722869` created the columns as
`sa.DateTime(timezone=True)`. Carrying the proposal would silently strip
tz-awareness from live device-login timestamps — a data change, dressed up as
noise in an unrelated diff.

Do not "fix" it by editing the model in passing either: that needs its own
migration and its own review, on a change that is about those columns.

### Apply migration:
```bash
alembic upgrade head
```

### Check current version:
```bash
alembic current
```

### Rollback one migration:
```bash
alembic downgrade -1
```

## API Routes Pattern
```python
# backend/app/api/routes/agents.py
from app.api.deps import CurrentUser, SessionDep

@router.put("/{id}", response_model=AgentPublic)
def update_agent(
    *,
    session: SessionDep,          # DB session (auto-injected)
    current_user: CurrentUser,    # Authenticated user (auto-injected)
    id: uuid.UUID,
    agent_in: AgentUpdate,
) -> Any:
    """Update an agent."""
    agent = session.get(Agent, id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Permission check
    if not current_user.is_superuser and (agent.owner_id != current_user.id):
        raise HTTPException(status_code=400, detail="Not enough permissions")

    # Use service layer
    updated_agent = AgentService.update_agent(
        session=session, agent_id=id, data=agent_in
    )
    return updated_agent
```

## Services Pattern
```python
# backend/app/services/agents/agent_service.py
from sqlmodel import Session, select

class AgentService:
    @staticmethod
    def update_agent(session: Session, agent_id: UUID, data: AgentUpdate) -> Agent | None:
        agent = session.get(Agent, agent_id)
        if not agent:
            return None

        # model_dump(exclude_unset=True) only updates provided fields
        update_dict = data.model_dump(exclude_unset=True)
        agent.sqlmodel_update(update_dict)

        session.add(agent)
        session.commit()
        session.refresh(agent)
        return agent
```

## Frontend Client Regeneration

### CRITICAL: Run after ANY backend model/route changes:
```bash
cd /path/to/cinna-core
source backend/.venv/bin/activate
bash scripts/generate-client.sh
```

### What it does:
1. Generates OpenAPI spec from backend
2. Moves to `frontend/openapi.json`
3. Runs `npm run generate-client`
4. Updates `frontend/src/client/` (types, services, schemas)

### Files auto-generated (DO NOT EDIT):
- `frontend/src/client/types.gen.ts` - TypeScript types
- `frontend/src/client/sdk.gen.ts` - Service classes
- `frontend/src/client/schemas.gen.ts` - Zod schemas

## Dependency Injection (FastAPI)
- `SessionDep` - Database session
- `CurrentUser` - Authenticated user (requires valid JWT)
- `TokenDep` - Raw JWT token
- `get_current_active_superuser` - Admin-only guard

## Common Patterns

### Update model fields:
1. Edit model in `backend/app/models/<domain>/` subfolder <!-- nocheck -->
2. Add field to `Agent`, `AgentPublic`, `AgentUpdate` classes
3. Generate migration: `alembic revision --autogenerate -m "..."`
4. Review and edit migration file if needed
5. Apply: `alembic upgrade head`
6. Regenerate client: `bash scripts/generate-client.sh`

### Add new endpoint:
1. Add route in `backend/app/api/routes/[domain].py`
2. Use service layer for business logic
3. Regenerate client: `bash scripts/generate-client.sh`
4. Use in frontend: `import { ServiceName } from "@/client"`

### New credential type that holds tokens

Add it to both `CredentialsService.SENSITIVE_FIELDS` and the in-container map in `backend/app/env-templates/app_core_base/core/server/security/credential_guard.py`, or the agent's output is not redacted for that type (a unit test checks the OAuth types). Whitelist steps: [Credentials Whitelist](../../agents/agent_credentials/credentials_whitelist.md#adding-new-credential-types).

### System-originated messages

A system-posted user row (task feedback, the `[Cinna]` capability continuation) must always call `SessionService.initiate_stream` after it is created; never gate the call on `interaction_status`. A pending row created mid-stream is not picked up on web sessions (only channel turns re-check pending rows), and `initiate_stream` queues behind the session lock while a stream runs. See [Message Ingress](../../flows/message_ingress.md).

### Fail-soft `except` around SQL

A fail-soft `except` around a SQL statement on a request session (shared with later queries) must run the statement in a savepoint, or a failure aborts the whole transaction and the next query fails. Use the manual form:

```python
sp = session.begin_nested()
try:
    ...  # the statement
except Exception:
    sp.rollback()
    raise  # or return the soft result after the rollback
sp.commit()
```

Do not use `with session.begin_nested():` in this repo: the test harness restarts its savepoint on `after_transaction_end`, which breaks the `with` form. Example: `CapabilityKnowledgeSource.search`.

### Run gate

`backend/app/services/agents/run_gate.py` decides whether core hands out the owner's token to a run. A new way to start a run passes `acting_user_id` only where the code authenticated the agent's owner; otherwise it leaves it out, which closes the gate (an unstamped message is someone else's). A new call that reaches the container outside a chat turn takes `owner_run`, `someone_else_run` or `user_access` (the owner's direct access takes no lease). `backend/tests/unit/test_run_gate_call_sites.py` fails until a new call site or `acting_user_id` stamp is listed there.

### Environment lifecycle manager

Always get it from `EnvironmentService.get_lifecycle_manager()` (a process-wide singleton); never construct `EnvironmentLifecycleManager()` in app code. The singleton is the one place the configured adapter and its per-environment instances live, so a second instance silently runs with a different adapter and loses instance state. Tests must patch `EnvironmentService.get_lifecycle_manager` (target `app.services.environments.environment_service.EnvironmentService.get_lifecycle_manager`) or use the `patch_environment_adapter` fixture, not a module-level `EnvironmentLifecycleManager` name. Test side: `backend/tests/README.md`.

- `DockerEnvironmentAdapter.execute_command` runs off the event loop and enforces `timeout` inside the container; never call `container.exec_run` directly from async code.

- A new lifecycle caller sets `env_action_context` inside its coroutine/thread body; spawn sites wrap coroutines in `bind_env_action_context`. See [Agent Environment Audit Log](../../agents/agent_environments/agent_env_audit_log_tech.md).

### Environment template changes

Any change to a template's hashed files (`Dockerfile`, `pyproject.toml`, `uv.lock` under `backend/app/env-templates/<template>/`) needs a bump of `LABEL env.version` in that Dockerfile and a new `{version, hash}` entry in `backend/app/env-templates/image_versions.lock.json`. `backend/tests/unit/test_template_image_versions.py` fails otherwise. Any change under `app_core_base/core/` bumps `app_core_base/core/VERSION`; a forgotten bump shows as a "core changed without version bump" flag in the env audit log and fails nothing. Engine pins and the manifest block are identical in all three templates; see [Admin Agent Environments](../../application/admin_agent_environments/admin_agent_environments_tech.md).

## Package Management
- **Backend**: `uv` (not pip)
- Install: `cd backend && uv sync`
- Add package: `uv add package-name`

## Environment Variables
- `.env` in project root
- Loaded by `backend/app/core/config.py`
- Access via `settings` object from `app.core.config`
