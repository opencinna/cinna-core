# Agent Workspace

This directory is the workspace where your agent operates.

## Build Mode

When you start a session in "building" mode, Claude Code SDK has access to this workspace with the following tools:

- **Read**: Read files and explore code
- **Edit**: Modify existing files
- **Write**: Create new files
- **Glob**: Find files by pattern
- **Grep**: Search code content
- **Bash**: Execute commands

Claude will help you:
- Write scripts and utilities
- Set up configurations
- Create project structures
- Debug and fix code

## Conversation Mode

In "conversation" mode, the agent uses pre-built tools and scripts from this workspace to help with tasks.

## Directory Structure

- `/credentials/` - Service credentials (read-only; read from scripts, never in chat)
- `/docs/` - The agent's prompts (`WORKFLOW_PROMPT.md`, …) and `CLI_COMMANDS.yaml`
- `/skills/` - One folder per capability, `skills/<name>/SKILL.md`
- `/scripts/` - Custom scripts, catalogued in `scripts/README.md`
- `/knowledge/` - Integration-specific knowledge base (API docs, schemas)
- `/files/` - Static assets shipped with the agent (lookup tables, templates)
- `/agent_api/` - Optional: the agent's REST API endpoints
- `/app-data/storage/` - Durable runtime data: SQLite state, reports, `STATUS.md`
- `/app-data/cache/` - Disposable, rebuildable caches
- `/app-data/uploads/` - Files users attach

## Python Packages

### Template Dependencies

The environment comes with pre-installed Python packages defined in the template's `pyproject.toml`:
- `fastapi` - Web framework
- `uvicorn` - ASGI server
- `pydantic` - Data validation
- `httpx` - Async HTTP client
- `requests` - HTTP library
- `claude-agent-sdk` - Claude Agent SDK
- `python-dotenv` - Environment variables

These are baked into the Docker image and updated when the environment is rebuilt.

### Custom Dependencies

For integration-specific packages (e.g., `odoo-rpc-client`, `salesforce-api`, `stripe`), use the **workspace requirements file**:

**File**: `/workspace/workspace_requirements.txt`

**How it works**:
1. Add package names to `workspace_requirements.txt` (one per line)
2. The platform installs `workspace_system_packages.txt` (apt), then `workspace_requirements.txt` (pip), then runs `agent_env_setup.sh`, on every new container (create, rebuild, bundle install) and on the next start or resume after any of the three files changes. When you edit one during a session, also run the step by hand so it works now.
3. The file persists across environment rebuilds
4. Template dependencies and custom dependencies are kept separate

**Example workflow**:
```python
# Install a package immediately
import subprocess
subprocess.run(["uv", "pip", "install", "odoo-rpc-client"], check=True)

# Add to workspace_requirements.txt for persistence
with open("/app/workspace/workspace_requirements.txt", "a") as f:
    f.write("odoo-rpc-client>=0.8.0\n")
```

**System packages and setup script**:

- `/workspace/workspace_system_packages.txt`: one apt package per line (several per line allowed; `#` comments allowed, also inline after a space); each package is a plain name, optionally with `=version`, `:arch` or `/release`.
- `/workspace/agent_env_setup.sh` holds post-install steps pip and apt cannot express, e.g. `python -m playwright install --with-deps chromium`. It runs as root in `/app/workspace` with bash after apt and pip, must be idempotent (it re-runs often), must not edit the three files or need credentials or plugins, and writes its output to `logs/agent_env_setup.log`. A failure shows the environment as "Action required". The script is skipped when the apt or pip step failed. Each step is stopped after 8 minutes (480 s).

```bash
#!/usr/bin/env bash
set -euo pipefail
python -m playwright install --with-deps chromium
```

**Why this separation?**:
- Template dependencies are system-level (updated via rebuild)
- Custom dependencies are workflow-specific (persist across rebuilds)
- Environment rebuilds can update template packages without losing your custom packages
