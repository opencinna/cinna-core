# GitHub Account - Technical Details

Business rules: [github_account.md](github_account.md).

## Config

`backend/app/core/config.py`: `GITHUB_APP_CLIENT_ID` (default OpenCinna's app; set but empty = off, read by the settings source in `config.py`; `.env.example` shows it commented), `GITHUB_APP_SLUG`, `GITHUB_WEB_URL`, `GITHUB_API_URL`. GitHub calls use httpx with a 20 s timeout, no redirects, `Link: next` followed only on the API origin, at most 50 pages per listing, bounded answer sizes.

## Models (`backend/app/models/github/github_account.py`)

- `GitHubAccount` (`github_account`): `user_id` (unique, FK CASCADE), `github_user_id`, `login`, `name`, `state` (`connected` | `reconnect`), `access_token` / `refresh_token` (Fernet via `encrypt_field`, NULL once dead), `access_expires_at`, `refresh_expires_at`, `generation` (+1 per sign-in, fences stale writes), `refresh_claim` / `refresh_claimed_until` (who refreshes now), `coverage` (JSONB: installations plus per-repository visibility), `coverage_checked_at`.
- `GitHubDeviceFlow` (`github_device_flow`): one per user; encrypted `device_code`, `user_code`, `verification_uri`, `interval_s`, `next_poll_at` (doubles as the poll claim), `expires_at`, `state`.
- Public shapes: `GitHubStatusPublic`, `GitHubInstallationPublic`, `GitHubDeviceFlowPublic`, `GitHubDeviceStatePublic`, `GitHubRepositoriesPublic`, `GitHubRepositoryPublic`. None carries a token or device code. Migration: `c7e2f93a10d4_github_account.py`.

## Routes (`backend/app/api/routes/github.py`, prefix `/api/v1/github`, `CurrentUser`, `no-store`)

| Route | Notes |
|-------|-------|
| `GET /github/status` | Stored state; reads coverage once for a fresh sign-in with none |
| `POST /github/refresh` | Re-read installations (at most every 10 s), return status |
| `POST /github/device` | Start or reuse the live sign-in |
| `GET /github/device/{flow_id}` | Poll; claims the poll in the database, one GitHub call |
| `DELETE /github/device/{flow_id}` | Cancel, 204 |
| `DELETE /github/account` | Sign out, 204; database only |
| `GET /github/repositories?owner=&q=&cursor=` | 50 per page, first 500 searched, `owner`'s first; 60/min per user |

`NoStoreRoute` (`backend/app/api/routes/_no_store.py`) sets `Cache-Control: no-store` on every route here.

Errors: `detail = {code, message}` from `errors.py`: `github_off` 404, `flow_not_found` 404, `sign_in` 409, `reconnect` 409, `github_unreachable` 502, `too_many_tries` 429.

## Services (`backend/app/services/github/`)

- `github_api.py`: the only module that talks to GitHub (device code, token poll, refresh, `/user`, installations, repositories, visibility).
- `device_flow_service.py`: `GitHubDeviceFlowService.start/poll/cancel/live_flow`. No poller of its own: the poll is claimed by moving `next_poll_at`, the call runs without a transaction, the result is written fenced by `id AND state = 'pending'`. Start limit: 5 per 10 min via `RateLimiter(window_seconds=600)`.
- `token_service.py`: `GitHubTokenService.get_access` (refresh when under `MIN_VALIDITY` = 10 min, claim held 30 s, losers wait up to 25 s) and `replace_refused` (forced refresh after a 401, not within 60 s of the last store). `bad_refresh_token` / `incorrect_client_credentials` mark `reconnect`; anything else is transient.
- `coverage_service.py`: `GitHubCoverageService.refresh/refresh_quietly/list_repositories`, plus the database-only `load_account` and `repository_state`, which a turn may use without waiting on GitHub. Routes wait at most 5 s; the read continues and is stored. A 401 (`GitHubTokenRefused`) triggers one `replace_refused` and one retry.
- `account_service.py`: `status`, `check_again`, `sign_out`.
- `GitHubAccess` (token plus whose it is) is what `agent_token_service` receives; no route exposes it directly.
- `agent_token_service.py`: `AgentGitHubTokenService.get_token(run, repo, op)` (`AgentRun` = agent, owner, environment ids; `AgentTokenRefusal(status, code, message, owner?, retry_after?)`). Calls GitHub under a 20 s answer limit (the wrapper waits 25 s), logs agent, env, repo, op, outcome and never the token.

## Agent token endpoint (`backend/app/api/routes/agent_github.py`)

`POST /api/v1/agent/github/token`, `AgentEnvContextDep` (the environment token, not a user), `no-store`. Body `AgentGitHubTokenRequest {repo: "owner/name" | null, op: "read" | "write"}`; answer `AgentGitHubTokenResponse {token, login, name, email, expires_at}` (`email` is the noreply address). Checks in coded order, refusals as `detail = {code, message}` (+ `owner` with `install`):

| Order | Check | Answer |
|---|---|---|
| 1 | GitHub off | 403 `unavailable` |
| 2 | `run_gate.refusal` (no owner run, someone else ran) | 403 `unavailable` |
| 3 | `repo` null | 403 `not_declared` ("name it with -R owner/repo") |
| 4 | not a repository name | 422 `invalid_request` |
| 5 | no plugin declares it, write on a read-only need, or not confirmed | 403 `not_declared` |
| 6 | access: not signed in / expired / app can't reach it | 409 `sign_in` / `reconnect` / `install` |
| 7 | GitHub unreachable or slow | 503 `unavailable` + `Retry-After: 5` |

The gate is checked again after the GitHub calls, right before answering. Declared and confirmed come from `plugin_repositories.repository_grant`.

## Frontend

- `components/UserSettings/GitHub/`: `GitHubCard` (hidden when `enabled` is false), `GitHubConnection`, `GitHubInstallationRow`.
- `components/GitHub/GitHubSignInStep.tsx`: code and link step of the device flow.
- `utils/githubDeviceTab.ts`: the tab and the copy made by the click that starts a sign-in. The blank tab opens inside the click, has its `opener` nulled, and is only ever sent to an `https://github.com` URL (closed otherwise, or when the start fails), so a server pointed at a fake GitHub gets no automatic tab.
- Hooks: `useGitHubStatus` (`GITHUB_QUERY_KEY`, `useGitHubRefresh`, `useRefreshGitHubOnReturn`), `useGitHubSignIn` (start, poll at the flow's `interval`, cancel).

## Tests

`backend/tests/api/users/github_account_test.py` and `github_account_concurrency_test.py`. `backend/tests/utils/fake_github.py` provides `FakeGitHub` (an httpx mock transport answering device, token, refresh, user, installations and repository endpoints, with scripted replies via `reply`/`during`), the `fake_github` fixture, and a `GitHubApi` test client with helpers `sign_in`, `start_sign_in`, `make_poll_due`. Tests assert no token or device code appears in responses.
