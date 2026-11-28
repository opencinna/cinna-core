# Admin Environments — API Reference

Auto-generated from OpenAPI spec. Tag: `admin-environments`

## GET `/api/v1/admin/agent-environments/`
**List Admin Environments**

> Not available via `cinna api` (excluded_path).

**Query parameters:**
- `template`: string | null
- `status`: string | null
- `is_stale`: boolean | null
- `in_use`: boolean | null
- `update_available`: boolean | null
- `owner_id`: string | null
- `search`: string | null
- `image_version`: string | null
- `opencode_version`: string | null
- `claude_code_version`: string | null
- `versions_current`: boolean | null
- `skip`: integer, default: `0`
- `limit`: integer, default: `100`

**Response:** `AdminAgentEnvironmentsPublic`

---

## POST `/api/v1/admin/agent-environments/bulk-rebuild`
**Bulk Rebuild Environments**

> Not available via `cinna api` (excluded_path).

**Request body** (`AdminBulkRebuildRequest`):
  - `environment_ids`: uuid[] (required)

**Response:** `AdminBulkRebuildResponse`

---

## POST `/api/v1/admin/agent-environments/{env_id}/rebuild`
**Rebuild Single Environment**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `env_id`: uuid

**Response:** `Message`

---
