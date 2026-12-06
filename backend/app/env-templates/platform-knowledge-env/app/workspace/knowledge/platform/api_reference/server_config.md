# Server Config — API Reference

Auto-generated from OpenAPI spec. Tag: `server-config`

## GET `/api/v1/server-config/access-policy`
**Get Access Policy**

**Response:** `AccessPolicyPublic`

---

## GET `/api/v1/server-config/landing`
**Get Landing Page**

**Response:** `LandingPagePublic`

---

## GET `/api/v1/server-config/disclaimer`
**Get Disclaimer**

**Response:** `DisclaimerPublic`

---

## GET `/api/v1/admin/server-config`
**Get Server Config**

> Not available via `cinna api` (excluded_path).

**Response:** `ServerConfig`

---

## PUT `/api/v1/admin/server-config`
**Update Server Config**

> Not available via `cinna api` (excluded_path).

**Request body** (`ServerConfigUpdate`):
  - `disclaimer_enabled`: boolean | null
  - `disclaimer_markdown`: string | null
  - `disclaimer_display_mode`: string | null
  - `local_agent_kit_enabled`: boolean | null
  - `landing_markdown`: string | null
  - `registration_mode`: string | null
  - `allowed_email_patterns`: string | null
  - `password_auth_enabled`: boolean | null
  - `google_auto_register`: boolean | null
  - `default_user_role`: string | null
  - `invite_include_desktop_default`: boolean | null
  - `addons_external_directories`: boolean | null
  - `addons_custom_mcp`: boolean | null
  - `addons_plugin_hooks`: boolean | null
  - `addons_stdio_mcp`: boolean | null
  - `addons_agent_proposals`: string | null
  - `voice_transcription_enabled`: boolean | null
  - `voice_transcription_provider_id`: string | null
  - `voice_transcription_monthly_minutes_per_user`: integer | null

**Response:** `ServerConfig`

---
