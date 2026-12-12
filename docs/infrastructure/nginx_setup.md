---
feature: nginx_setup
domain: infrastructure
one_liner: "Reverse-proxy setup: one unified production config routes every backend path, plus the frontend container nginx and the rules for adding a backend path."
primary_label: reference
docs:
  data volumes: data_volumes.md
  deployment: deployment.md
---
# Nginx Setup

## Purpose

The Cinna platform relies on nginx in two places:

- **Production reverse proxy**: terminates TLS and routes each request either to the backend or to the frontend SPA. Its Cinna part is the unified config in [Production setup](#production-setup).
- **Frontend container nginx** (`frontend/nginx.conf`): serves the static SPA build and proxies the backend paths, so the frontend container can be the entry point in local docker-compose.

A backend path missing from the proxy falls through to the SPA's `try_files` and answers `200 text/html` with the SPA shell. The failure then looks like a frontend bug (a blank viewer, a CORS error, a JSON parse error in a client) rather than a routing gap.

## Production setup

Paste the config below into the site's `server { ... }` block, replacing any per-path Cinna blocks from older setups, and set the backend address in both `proxy_pass` lines. TLS, `root`, `index` and server-level headers stay in the operator's server config.

```nginx
# ── Backend: every path the backend owns, one block ──────────────────────────
#   api/            REST API (incl. /api/agent-start, /api/cli-setup, /api/v1/hooks)
#   mcp/            MCP Streamable HTTP (SSE) + MCP OAuth
#   ws/             Socket.IO realtime events (WebSocket)
#   acp/            ACP connectors (WebSocket)
#   a/              artifact content (sandboxed; backend sets CSP + CORS)
#                   (d/, dashboard frames, has its own unlogged block below)
#   d/              dashboard component frames (sandboxed; backend sets CSP + CORS; never logged)
#   agent-hooks/    agent webhooks (public)
#   agent-start     Local Agent Kit pasteable URL (also /agent-start/<path>)
#   .well-known/... OAuth metadata (RFC 9728 / RFC 8414), desktop/mobile discovery
location ~ ^/(api/|mcp/|ws/|acp/|a/|agent-hooks/|agent-start(/|$)|\.well-known/(oauth-protected-resource|oauth-authorization-server|cinna-desktop|cinna-app)) {
    proxy_pass http://localhost:8000;
    proxy_http_version 1.1;

    # WebSocket when the client asks for an upgrade, plain HTTP otherwise.
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection $http_connection;

    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;

    # SSE (MCP, CLI exec), the CLI sync tunnel, the env console and artifact
    # range requests must stream and must not be cut while idle.
    proxy_buffering off;
    proxy_cache off;
    proxy_read_timeout 3600s;
    proxy_send_timeout 3600s;

    # Largest upload (file uploads, UPLOAD_MAX_FILE_SIZE_MB). Smaller per-route
    # limits (skills 17 MiB, artifacts 55 MiB) are enforced by the backend.
    client_max_body_size 100m;
}

# ── Dashboard component frames: /d/v/<cap>/<path> ───────────────────────────
# The path carries the frame capability and may carry page data, so nothing
# about these requests is logged. The backend sets CSP sandbox + CORS headers.
# `^~` makes this prefix location win over the regex locations.
location ^~ /d/ {
    access_log off;
    log_not_found off;
    # Upstream errors would log the request line (cap, path, query) otherwise.
    error_log /dev/null crit;

    proxy_pass http://localhost:8000;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}

# ── Desktop agents: git smart HTTP (clone / pull / push) ─────────────────────
# Separate only because pushes exceed the general body limit.
# Values match GIT_MAX_PUSH_BYTES and GIT_HTTP_TIMEOUT_SECONDS.
location /git/ {
    proxy_pass http://localhost:8000;
    proxy_http_version 1.1;

    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;

    proxy_buffering off;
    proxy_request_buffering off;
    proxy_cache off;
    client_max_body_size 256m;
    proxy_read_timeout 600s;
    proxy_send_timeout 600s;
}

# ── Frontend SPA: everything else ────────────────────────────────────────────
location / {
    # The SPA and static files never reach the backend: mark them noindex here.
    add_header X-Robots-Tag "noindex, nofollow, noarchive, nosnippet, noimageindex" always;
    try_files $uri $uri/ /index.html;
}
```

It holds three locations:

| Location | Routes | Why it is separate |
|----------|--------|--------------------|
| `~ ^/(api/\|mcp/\|ws/\|acp/\|a/\|agent-hooks/\|agent-start(/\|$)\|\.well-known/(...))` | every backend path except git | one transport profile fits all of them (below) |
| `/d/` | dashboard component frames: [Agent Components](../application/user_dashboards/agent_components.md) | content origin, never logged, see below |
| `/git/` | desktop agent git smart HTTP | pushes need a 256 MiB body and no request buffering |
| `/webapp/` | public webapp share pages (`/webapp/<token>?embed=1`) | iframed by third-party sites, so it carries the SPA headers minus `X-Frame-Options` and `frame-ancestors` |
| `/` | the SPA, `try_files $uri $uri/ /index.html`, plus `/robots.txt` | static files; carries `X-Robots-Tag` and the security headers itself |

**Backend block transport profile.** It is tuned to the most demanding route it carries, which is harmless for the rest:

- `proxy_http_version 1.1`, `Upgrade $http_upgrade`, `Connection $http_connection`: WebSocket handshakes (`/ws/`, `/acp/`, CLI sync tunnel, env console) are upgraded, and plain requests stay plain. Passing the client's own `Connection` header avoids a `map`, which would have to live in the `http` context (awkward on managed hosts such as Forge).
- `proxy_buffering off`, `proxy_cache off`: SSE (MCP, CLI exec) and artifact range responses stream. Artifact content must not be cached at the proxy, because the view capability is re-checked on every request.
- `proxy_read_timeout`/`proxy_send_timeout 3600s`: long-lived tunnels and terminals are not cut while idle. The trade-off is that a hung API request is held up to an hour instead of 60 s.
- `client_max_body_size 100m`, the largest upload (`UPLOAD_MAX_FILE_SIZE_MB`). Smaller per-route caps are enforced by the backend with a JSON 413: skill publish 17 MiB, artifacts `ARTIFACT_MAX_REVISION_BYTES + ARTIFACT_UPLOAD_OVERHEAD_BYTES` (55 MiB). The CLI file upload (`PUT /api/v1/cli/agents/{agent_id}/workspace/file`) is the exception: its cap is exactly 100 MiB, so it needs `101m` and an unbuffered request body (see [Cinna CLI](#cinna-cli-apiv1cli)).
- `POST /api/v1/messages` has its own block with `client_max_body_size 55m` (50 MiB of message files plus form overhead; [User Messages](../application/user_messages/user_messages_tech.md)). The CLI's message drafts (`^/api/v1/cli/(account|agents/[^/]+)/messages/drafts$`) have their own block with the same 55m.
- `large_client_header_buffers 4 32k` (frontend container nginx): CLI workspace routes carry up to 200 `exclude` patterns in the URL, and the nginx default (8k) answers an HTML 414. The practical limit is a request line under 32 KB (an outer proxy may allow less), well below 200 x 1024 characters.
- Forwarded headers: `Host`, `X-Real-IP`, `X-Forwarded-For`, `X-Forwarded-Proto`.
- No `add_header`. The backend sets CSP, CORS, framing and `X-Robots-Tag` headers itself (see [Artifact content](#artifact-content-a)).

**Security headers (local `frontend/nginx.conf`).** `location /` adds `X-Frame-Options SAMEORIGIN`, `Content-Security-Policy: frame-ancestors 'self'`, `X-Content-Type-Options nosniff`, `Referrer-Policy strict-origin-when-cross-origin` and `Strict-Transport-Security $hsts`. `$hsts` comes from a `map` on `X-Forwarded-Proto` at `http` level: `max-age=31536000` when the request arrived over https behind a TLS-terminating proxy, empty (not emitted) otherwise, so the plain-http localhost stack gets no HSTS. The rest of the CSP is a build-time `<meta>` injected by `frontend/vite.config.ts` (`buildContentSecurityPolicy`): `default-src 'self'`, `script-src` self plus Google sign-in, `object-src 'none'`, and `connect-src`, `img-src` and `frame-src` that add the API origin (`VITE_API_URL`, plus its `ws` form for `connect-src`) and `https:` (brand-theme assets and an artifacts content origin unknown at build time). The backend adds `nosniff`, `Referrer-Policy` and HSTS (https only, `SECURITY_HSTS_MAX_AGE_SECONDS`) itself where absent, never framing headers, because the SPA iframes backend content.

**`/webapp/`.** A webapp share can be embedded in someone else's site, so this location repeats the SPA headers without `X-Frame-Options` and `frame-ancestors`. It serves the shell with `try_files /index.html =404`: a `try_files` file argument that is not the last one is served in place, whereas ending on a URI would internal-redirect to `location /` and bring the framing headers back. Because nginx stops inheriting `add_header` in a location that has its own, each location repeats the header set.

**Search engines.** Nothing Cinna serves is meant to be indexed: share, webapp, guest and artifact links carry their credential in the URL. The backend stamps `X-Robots-Tag: noindex, nofollow, noarchive, nosnippet, noimageindex` on every response, `location /` adds the same header to the SPA and static files, and `index.html` carries the matching `<meta name="robots">`. The SPA ships a `/robots.txt` (served by `location /`) that allows crawling on purpose: a crawler only sees `noindex` on a page it may fetch, and a `Disallow: /` URL can still be listed bare. Keep the `add_header` line in `location /`. Note that nginx stops inheriting the `server` block's `add_header` lines in a location that has its own, so repeat any server-wide headers (HSTS and the like) inside `location /`.

**Placement.** nginx picks a matching regex location over prefix ones, so the backend block always beats `location /`. Among regex locations the first match in file order wins, so the config must sit **above** any other regex location in the server block. Otherwise an earlier `location ~* \.(js|css)$` cache rule would capture `/a/v/<cap>/app.js`, for example. A `location ~ /\.(?!well-known)` dotfile deny rule placed below keeps working for non-backend paths.

**Upgrades.** A Cinna release that adds an origin-root backend path changes the regex here. Re-apply it on upgrade.

**Check after reload.** Every path must print `0` (the backend answered); `1` means the SPA shell answered:

```bash
H=https://your-host
for p in /api/v1/utils/health-check/ /a/v/x/x /d/v/x/x /git/x.git/info/refs \
         /agent-start /agent-hooks/x /mcp/x /.well-known/cinna-desktop \
         /.well-known/oauth-authorization-server; do
  printf '%-42s ' "$p"; curl -s "$H$p" | grep -c 'id="root"'
done
```

## Backend paths

Everything outside these paths belongs to the SPA. Task-trigger webhooks (`/api/v1/hooks/{id}`), the CLI setup bootstrap (`/api/cli-setup/...`), the OpenAPI schema and the kit alias `/api/agent-start` all sit under `api/`.

| Path | Feature | Why at the origin root |
|------|---------|------------------------|
| `/api/` | all REST API traffic, incl. the CLI, env-console and voice transcription WebSockets/SSE | — |
| `/mcp/` | MCP Streamable HTTP and MCP OAuth: [MCP Integration](../application/mcp_integration/agent_mcp_architecture.md), [App MCP Server](../application/app_mcp_server/app_mcp_server_tech.md) | URLs held by external MCP clients |
| `/ws/` | Socket.IO realtime events: [Realtime Events](../application/realtime_events/event_bus_system.md) | Socket.IO mount |
| `/acp/` | ACP connectors (WebSocket, `ACP_SERVER_BASE_URL`) | URLs held by ACP clients |
| `/a/` | artifact content: [Artifacts](../application/artifacts/artifacts.md) | content origin, see below |
| `/git/` | desktop agent git: [Desktop Agents in the Catalog](../application/catalog/desktop_agents.md) | clone URLs held by desktops, no `/api/` alias |
| `/agent-hooks/` | agent webhooks: [Agent Webhooks](../agents/agent_webhooks/agent_webhooks.md) | short URLs held by external systems |
| `/agent-start` | Local Agent Kit: [Local Agent Kit](../application/local_agent_kit/local_agent_kit.md) | the pasteable URL |
| `/.well-known/oauth-protected-resource` | RFC 9728 metadata for MCP OAuth | RFC requires the root |
| `/.well-known/oauth-authorization-server` | RFC 8414 metadata for MCP OAuth | RFC requires the root |
| `/.well-known/cinna-desktop` | Cinna Desktop discovery: [Desktop App Authentication](../application/desktop_auth/desktop_auth.md) | fetched before login, no API prefix known yet |
| `/.well-known/cinna-app` | Cinna Mobile discovery (`/app-auth` surface) | same as `cinna-desktop` |

### Cinna CLI (`/api/v1/cli/`)

`WS /api/v1/cli/agents/{agent_id}/sync-stream` (Mutagen tunnel) and `POST /api/v1/cli/agents/{agent_id}/exec` (SSE) need the WebSocket upgrade, unbuffered responses and the 3600 s timeouts. The unified backend block provides all three. Older setups need a dedicated `location /api/v1/cli/` block before `/api/`.

`PUT /api/v1/cli/agents/{agent_id}/workspace/file` takes a raw body of up to 100 MiB (`MAX_UPLOAD_BYTES`, 104857600 bytes). It needs `client_max_body_size 101m` and `proxy_request_buffering off` on that path, so the body streams through. `frontend/nginx.conf` has a regex location `^/api/v1/cli/agents/[^/]+/workspace/file$` for this, with the same proxy settings as `/api/v1/cli/`; it is not set on the whole block, because the JSON routes there read bodies into memory and keep nginx's 1 MB default. A server with its own proxy in front must allow the same size on this path: the unified `/api/` block above (100m) is a byte short of a full 100 MiB upload, so raise it to `101m` there or add the path. Without it nginx answers an HTML `413` before the backend sees the request. See [Cinna CLI Integration](../application/cinna_cli_integration/cinna_cli_integration.md).

### Agent Environment Console (`/api/v1/env-console/`)

`WS /api/v1/env-console/{id}/terminal` and `WS .../{id}/logs/stream` are WebSocket-only routes. Behind a block without upgrade headers the handshake arrives as a plain `GET` and Starlette returns 404. Browsers cannot set `Authorization` on a WebSocket handshake, so the JWT travels in `?token=`. The proxy must not strip the query string. The routes sit under their own `/env-console` prefix so that a per-path setup can unbuffer them without unbuffering the REST environment routes. See [Agent Environment Console](../agents/agent_environments/agent_env_console.md).

### Voice transcription (`/api/v1/speech/stream`)

`WS /api/v1/speech/stream` is the voice transcription relay used by Cinna Desktop (and later the mobile app). It is WebSocket-only, so behind a block without upgrade headers the handshake reaches the backend as a plain `GET` and fails. The unified backend block above already upgrades it and its 3600 s timeouts cover the 30-minute session cap; nothing to add. Per-path setups need an exact-match block before `/api/` (`location = /api/v1/speech/stream`, upgrade headers, `proxy_buffering off`, 3600 s timeouts), as the local `frontend/nginx.conf` has. Auth is an `Authorization: Bearer` header at the upgrade, never a query parameter, so the URL holds no secret.

### Artifact content (`/a/`)

Paths `/a/v/<cap>/<path>` and `/a/z/<cap>`, all methods. The backend's `ArtifactContentMiddleware` answers the `OPTIONS` preflight itself, and an unknown `/a/...` path gets its 404 with sandbox headers. The pattern keeps the trailing slash, so the SPA pages `/artifacts` and `/artifact/<id>` are not captured.

- **Which host.** The host of `artifacts_content_origin`: `ARTIFACTS_CONTENT_ORIGIN`, else `BACKEND_BASE_URL`, else `FRONTEND_HOST`. With a split API host the API host's proxy must route `/a/`. See [Artifacts tech: Deployment](../application/artifacts/artifacts_tech.md#deployment).
- **Headers.** Do not add or override CSP, CORS or `X-Frame-Options`. The backend sets the sandbox CSP, `frame-ancestors <FRONTEND_HOST origin>` and `Access-Control-Allow-Origin: *`. nginx inheritance rule: a location without its own `add_header` inherits all of the `server` block's. A server-wide `X-Frame-Options SAMEORIGIN` is harmless while content shares the SPA's host, and blocks the viewer iframe once the content origin is another host. In that case move such headers into `location /`.
- **Logs.** The capability is part of the URL path, so it appears in access logs. Treat them as sensitive (caps are short-lived and re-checked per request).
- **Rule.** Never add a cookie-authenticated API with `SameSite=None`. Artifact content is credential-free by design.
- **Symptom when not routed.** The viewer is blank, and the console shows `Cross-Origin Request Blocked ... /assets/index-<hash>.js (Reason: CORS header 'Access-Control-Allow-Origin' missing)` plus `Module source URI is not allowed in this document` at `index.html:13`. The SPA shell was served into the sandboxed iframe, whose origin is opaque (`null`), so its `crossorigin` module script fails CORS. The markdown, CSV and PDF viewers fail too, because they fetch `/a/v/...` and get HTML back.
- **Verify.** `curl -si https://<content host>/a/v/invalid/x` returns `404` with `content-security-policy: sandbox ...` and `access-control-allow-origin: *`.

### Dashboard component frames (`/d/`)

Paths `/d/v/<cap>/<path>`, GET and HEAD (other methods get 405). Served by the same backend middleware as `/a/` (preflight, 404 with sandbox headers), on the content origin.

- **Never logged.** The path carries the frame cap and can carry page data. The location sets `access_log off`, `log_not_found off` and `error_log /dev/null crit` (without the `error_log` line, an upstream error would write the request line). The backend drops `/d/` from `uvicorn.access` and scrubs it from Sentry. In the production config this is a separate `location ^~ /d/` block rather than part of the shared regex, so the logging switches apply to it only.
- **Which host.** As for `/a/`: the host of `artifacts_content_origin`; with a split API host that host's proxy must route `/d/`.
- **Verify.** `curl -si https://<content host>/d/v/invalid/x` returns `404` with `content-security-policy: sandbox ...` and `access-control-allow-origin: *`, and leaves no line in the access or error log.
- **Local dev.** `frontend/vite.config.ts` proxies `^/d/` to `VITE_API_URL`; `frontend/nginx.conf` carries `location /d/` with the same three logging directives.

See [Agent Components tech](../application/user_dashboards/agent_components_tech.md#frame-content-host-dvcappath).

### Local Agent Kit (`/agent-start`)

`/agent-start` is what a user pastes into a coding assistant. A plain browser gets an HTML landing page. The pattern `agent-start(/|$)` matches `/agent-start`, `/agent-start/` and `/agent-start/<path>`, but not a future SPA route such as `/startup` or `/agent-starter`. A plain prefix `agent-start` would match those, because nginx prefix matching is on the raw string. Responses are `Cache-Control: public, max-age=300` and the same for every caller.

The router is mounted a second time under `/api/agent-start`, and every link inside the kit points at that alias. An instance whose proxy lacks the `/agent-start` route still serves a working kit; only the pretty URL fails.

**Local dev (Vite).** The Vite dev server has no nginx in front, so `frontend/vite.config.ts` carries `server.proxy` entries for `^/agent-start(/|$)` and `^/a/` → `VITE_API_URL`.

### Git smart HTTP (`/git/`)

`/git/<repo_id>.git/...` clones and pushes stream packs both ways. The block uses `proxy_buffering off`, `proxy_request_buffering off`, `client_max_body_size 256m` (= `GIT_MAX_PUSH_BYTES`) and 600 s timeouts (= `GIT_HTTP_TIMEOUT_SECONDS`). There is deliberately no `/api/` alias.

### Credential writes (`/api/v1/credentials`, setup-credentials)

A `file` credential's upload is 1 MiB decoded, about 1.40 MB of base64, above the 1 MB body default of the `/api/` block. `frontend/nginx.conf` has a regex location for `POST /api/v1/credentials/`, `PUT /api/v1/credentials/{id}` and `PUT /api/v1/agents/{id}/setup-credentials/{cid}` with `client_max_body_size 2m`; the backend answers 422 `file_too_large` above 1 MiB. A production proxy in front must allow the same body size on those paths. See [Secret File Credentials](../agents/agent_credentials/file_credentials.md).

## Frontend container nginx

`frontend/nginx.conf` is baked into the frontend image. It keeps per-path blocks with `set $upstream http://backend:8000; proxy_pass $upstream;` and Docker's resolver, so nginx starts even before the backend container resolves. It must route the same backend paths as the production config, apart from those local docker-compose never sends through it (`/mcp/`, `/ws/`, `/acp/`, `/agent-hooks/`; the SPA reaches the backend directly via `VITE_API_URL`). `frontend/nginx-backend-not-found.conf` is a mountable snippet that returns 404 for `/api`, `/docs`, `/redoc` when the frontend container runs without a backend.

## Adding a backend path

1. **Prefer `/api/`.** A route under `/api/` needs no proxy change on any deployment. Add an origin-root path only when a spec requires it (`/.well-known/*`) or the URL is user-facing and has to be short (pasted, or stored by external systems).
2. For an origin-root path:
   - add it to the regex in [Production setup](#production-setup) (and to the comment list above it)
   - add a block to `frontend/nginx.conf`, plus a `server.proxy` entry in `frontend/vite.config.ts` if it is hit from the browser in local dev
   - add a row to [Backend paths](#backend-paths)
   - add it to the check loop under [Production setup](#production-setup)
3. Prefer serving the route under an `/api/...` alias as well (as `/agent-start` does), so a deployment that has not re-copied the file degrades to "the short URL fails" rather than "the feature fails".
4. Say in the release notes that operators must re-apply the production config.
5. A route whose needs exceed the backend block (bigger bodies, request streaming) gets its own location in the config, like `/git/`.

## Integration Points

- [Artifacts](../application/artifacts/artifacts.md): `/a/` and the backend-enforced upload cap
- [Agent Components](../application/user_dashboards/agent_components.md): `/d/`
- [MCP Integration](../application/mcp_integration/agent_mcp_architecture.md): `/mcp/`, `/.well-known/oauth-protected-resource`, `/.well-known/oauth-authorization-server`
- [App MCP Server](../application/app_mcp_server/app_mcp_server.md): shares `/mcp/` with per-agent MCP servers
- [Desktop App Authentication](../application/desktop_auth/desktop_auth.md): `/.well-known/cinna-desktop`, `/.well-known/cinna-app`
- [Desktop Agents in the Catalog](../application/catalog/desktop_agents.md): `/git/`
- [Realtime Events](../application/realtime_events/event_bus_system.md): `/ws/`
- [Cinna CLI Integration](../application/cinna_cli_integration/cinna_cli_integration.md): `/api/v1/cli/` (WebSocket sync tunnel, SSE exec stream)
- [Agent Environment Console](../agents/agent_environments/agent_env_console.md): `/api/v1/env-console/` (WebSocket terminal and logs follow)
- [Voice Transcription Relay](../application/voice_transcription/voice_transcription.md): `/api/v1/speech/stream` (WebSocket)
- [Agent Webhooks](../agents/agent_webhooks/agent_webhooks.md): `/agent-hooks/` (public, no JWT)
- [Task Triggers](../application/input_tasks/task_triggers.md): `/api/v1/hooks/` (public, no JWT; under `/api/`)
- [Local Agent Kit](../application/local_agent_kit/local_agent_kit.md): `/agent-start`, with the `/api/agent-start` alias as the fallback
- [Data Volumes](data_volumes.md): storage mounts behind these routes
