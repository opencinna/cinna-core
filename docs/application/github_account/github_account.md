---
feature: github_account
domain: application
one_liner: "Lets a user sign in to GitHub from Settings (device flow) so Cinna knows which repositories the OpenCinna GitHub App reaches for them."
docs:
  tech: github_account_tech.md
---
# GitHub Account

## Purpose

A user connects their GitHub account to Cinna. Cinna stores the sign-in and reads which repositories the OpenCinna GitHub App has been installed on for that user.

**Today this is only a connection.** No agent, environment or container receives a GitHub token yet; handing one out is a later slice. When a token is used, it reaches every repository of every installation of the app that the user can see, not only the repositories a single agent needs.

## Switched off by default

The feature is on only when `GITHUB_APP_CLIENT_ID` is set. It is empty by default, and then:

- `GET /api/v1/github/status` answers `enabled: false`, and the Settings card is not shown.
- Every other GitHub route answers 404 `github_off`.

Other settings: `GITHUB_APP_SLUG` (default `opencinna`, builds the install link), `GITHUB_WEB_URL` and `GITHUB_API_URL` (defaults to github.com; changed only to point a test server at a fake GitHub). No client secret is needed because sign-in uses the device flow.

## Core Concepts

- **Device flow** - the user is shown a short code and a GitHub page; they enter the code on github.com and approve. Cinna polls GitHub meanwhile.
- **Installation** - an owner (user or organization) on which the OpenCinna app is installed, either on all repositories or on selected ones.
- **Coverage** - the set of repositories Cinna can reach through the user's installations: the installations and, for "selected" ones, their repositories. Cinna reads it from GitHub, caches it on the account, and re-reads it at most every 10 seconds per user (a repository no installation covers: once a minute). A public repository that is not covered is still readable, so a read-only need on it counts as ready.

## States

| State | Meaning |
|-------|---------|
| `signed_out` | No account stored (also what a switched-off server reports) |
| `connected` | Signed in; the token works or can be refreshed |
| `reconnect` | GitHub no longer accepts the refresh token, or the token pair ran out; the user must sign in again |

A sign-in in progress ends as `connected`, `denied`, `expired` or `failed`. Repository standing (used by later slices) is one of `needs_choice`, `unsupported_host`, `needs_sign_in`, `needs_reconnect`, `needs_access`, `ready`, `unknown`.

## User Flows

### Connect

1. Settings > Security > GitHub card, "Connect GitHub".
2. The card shows a code and a link to github.com; the user approves there. The page polls every `interval` seconds; a reload resumes the same sign-in (the status carries the live flow). The user can cancel.
3. When connected, the card shows the login and the installations with "manage" links, plus an "install the app" link when nothing is installed. Returning to the tab after visiting GitHub re-reads the installations; there is also an explicit check-again action.

### Sign out

"Sign out" deletes Cinna's stored account and any sign-in in progress. It does not revoke the app: **full revoke is done on github.com** (Settings > Applications). Cinna makes no revoke call.

## Business Rules

- One account and at most one sign-in in progress per user. Starting again returns the live sign-in; more than 5 starts in 10 minutes answer 429 `too_many_tries`.
- Tokens are encrypted at rest and never appear in any API response, log or error message.
- Cinna never hands out a token with under 10 minutes of life left; it refreshes first. GitHub rotates both tokens on refresh, so a refresh is claimed in the database so only one runs at a time.
- **On a 401 from GitHub** for a token Cinna thought valid (for example revoked on github.com): one forced refresh and a retry. The user is moved to `reconnect` only when GitHub refuses the refresh token. If the forced refresh is not possible right now (the pair was stored under a minute ago) or GitHub cannot be reached, the sign-in is kept and the call answers 502 `github_unreachable`.
- GitHub being unreachable, slow or answering 5xx never signs the user out.
- **Rate limits**: the repository picker (`GET /github/repositories`) allows 60 requests a minute per user (429 with `Retry-After`); coverage re-reads are throttled as above; sign-in starts as above.
- **No database connection is held over a GitHub call.** Handlers copy what they need, commit to give the connection back, call GitHub, and write the result in a fresh short transaction, fenced so a cancelled or replaced sign-in drops what it fetched.
- All routes answer `Cache-Control: no-store`.
- **Stored tokens that can no longer be decrypted** (the server key changed) are kept, not cleared, and the account is not marked `reconnect`: the status still shows `connected` while the cached expiry looks fine, yet any call that needs a token answers the reconnect error (409 `reconnect`). Signing in again replaces them.

## Integration Points

- Settings page Security tab (`frontend/src/routes/_layout/settings.tsx`) renders the card; see [User 2FA](../user_2fa/user_2fa.md) for the other Security cards.
- Plugin needs, token hand-out to agents and the in-container helpers are later slices and read the cached coverage and the token service from here.
- Tests: `backend/tests/api/users/github_account_test.py` and `github_account_concurrency_test.py`, against the in-process fake GitHub in `backend/tests/utils/fake_github.py`.

Tech details: [github_account_tech.md](github_account_tech.md).
