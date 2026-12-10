# Admin Oauth Apps — API Reference

Auto-generated from OpenAPI spec. Tag: `admin-oauth-apps`

## GET `/api/v1/admin/oauth-apps`
**List Oauth Apps**

> Not available via `cinna api` (excluded_path).

**Response:** `OAuthAppsAdminPublic`

---

## POST `/api/v1/admin/oauth-apps`
**Create Oauth App**

> Not available via `cinna api` (excluded_path).

**Request body** (`OAuthAppCreate`):
  - `name`: string (required)
  - `description`: string | null
  - `authorization_endpoint`: string (required)
  - `token_endpoint`: string (required)
  - `revocation_endpoint`: string | null
  - `userinfo_endpoint`: string | null
  - `api_base_url`: string | null
  - `issuer`: string | null
  - `match_uris`: array | null
  - `default_service_uri`: string | null
  - `client_id`: string (required)
  - `client_secret`: string | null
  - `scopes`: string
  - `token_endpoint_auth_method`: "client_secret_post" | "client_secret_basic" | "none"
  - `agent_params`: object
  - `use_pkce`: boolean
  - `enabled`: boolean

**Response:** `OAuthAppAdminPublic`

---

## POST `/api/v1/admin/oauth-apps/discover`
**Discover Oauth App**

> Not available via `cinna api` (excluded_path).

**Request body** (`OAuthAppDiscoverRequest`):
  - `issuer_url`: string (required)

**Response:** `OAuthAppDiscoverResponse`

---

## GET `/api/v1/admin/oauth-apps/{app_id}`
**Get Oauth App**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `app_id`: uuid

**Response:** `OAuthAppAdminPublic`

---

## PATCH `/api/v1/admin/oauth-apps/{app_id}`
**Update Oauth App**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `app_id`: uuid

**Request body** (`OAuthAppUpdate`):
  - `name`: string | null
  - `description`: string | null
  - `authorization_endpoint`: string | null
  - `token_endpoint`: string | null
  - `revocation_endpoint`: string | null
  - `userinfo_endpoint`: string | null
  - `api_base_url`: string | null
  - `issuer`: string | null
  - `match_uris`: array | null
  - `default_service_uri`: string | null
  - `client_id`: string | null
  - `client_secret`: string | null
  - `scopes`: string | null
  - `token_endpoint_auth_method`: string | null
  - `agent_params`: object | null
  - `use_pkce`: boolean | null
  - `enabled`: boolean | null

**Response:** `OAuthAppAdminPublic`

---

## DELETE `/api/v1/admin/oauth-apps/{app_id}`
**Delete Oauth App**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `app_id`: uuid

---
