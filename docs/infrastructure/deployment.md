# Production Deployment

How to roll out a new backend version without disturbing agent environments. Reverse proxy: [Nginx Setup](nginx_setup.md). Persistent mounts: [Data Volumes](data_volumes.md).

## Deploy

Do not run `docker compose down`. `up -d` recreates the backend only when its image or config changed.

```bash
docker compose -f docker-compose.yml build backend
docker compose -f docker-compose.yml up -d backend
docker compose -f docker-compose.yml exec backend alembic upgrade head
```

Use `-f docker-compose.yml` explicitly so `docker-compose.override.yml` (dev server settings) is not loaded.

## Why `down` is risky

The `agent-bridge` network is owned by the main compose project (`docker-compose.yml`, `networks.agent-bridge`). Every agent environment is a separate compose project that joins it as an external network (`external: true`, `name: agent-bridge` in each `backend/app/env-templates/*/docker-compose.template.yml`). So `down` on the main project never stops or removes environment containers, but it does try to delete the network.

| Environments during `down` | Network | Effect |
|----------------------------|---------|--------|
| At least one running | Kept ("Resource is still in use", exit 0) | Running environments keep running and suspended ones wake normally, because the network is kept. The backend is unavailable until `up`, and responses streamed through it are interrupted. The new backend rejoins the same network. |
| None running (all suspended or stopped) | Deleted; `up` creates it with a new id | Stopped containers are still bound to the old id. On the next start the container is recreated: workspace and host-mounted data are kept, anything installed only inside the container is lost, and the full workspace setup runs again, so the first wake is slower. |

`down` without `-f` also loads `docker-compose.override.yml` when present, so it stops `db` and the other services there too. `up -d backend` brings back neither them nor the frontend.

## Recovery

`DockerEnvironmentAdapter.start()` (`backend/app/services/environments/adapters/docker_adapter.py`) detects a stopped container whose network id no longer exists while a network of the same name does (`_has_stale_network`). It removes that container by id, without force (`_remove_container_with_stale_network`), and plain `up -d` creates a new one.

On older versions, waking such an environment fails with `network <id> not found`; rebuild the environment.

See [Agent Environments](../agents/agent_environments/agent_environments.md) for stop, suspend and activation behaviour.
