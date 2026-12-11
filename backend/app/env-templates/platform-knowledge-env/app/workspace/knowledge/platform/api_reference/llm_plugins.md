# Llm Plugins — API Reference

Auto-generated from OpenAPI spec. Tag: `llm-plugins`

## POST `/api/v1/llm-plugins/marketplaces`
**Create Marketplace**

**Request body** (`LLMPluginMarketplaceCreate`):
  - `url`: string (required)
  - `git_branch`: string
  - `ssh_key_id`: string | null
  - `public_discovery`: boolean
  - `type`: "claude" | "codex" | "skills"
  - `access_mode`: "allow_all" | "allowlist" (required)

**Response:** `LLMPluginMarketplacePublic`

---

## GET `/api/v1/llm-plugins/marketplaces`
**List Marketplaces**

**Query parameters:**
- `include_public`: boolean, default: `True`

**Response:** `LLMPluginMarketplacesPublic`

---

## POST `/api/v1/llm-plugins/marketplaces/check`
**Check Marketplace**

**Request body** (`MarketplaceCheckRequest`):
  - `id`: string | null
  - `url`: string | null
  - `git_branch`: string | null
  - `ssh_key_id`: string | null
  - `type`: string | null

**Response:** `MarketplaceCheckResult`

---

## GET `/api/v1/llm-plugins/marketplaces/{marketplace_id}`
**Get Marketplace**

**Path parameters:**
- `marketplace_id`: uuid

**Response:** `LLMPluginMarketplacePublic`

---

## PUT `/api/v1/llm-plugins/marketplaces/{marketplace_id}`
**Update Marketplace**

**Path parameters:**
- `marketplace_id`: uuid

**Request body** (`LLMPluginMarketplaceUpdate`):
  - `name`: string | null
  - `description`: string | null
  - `owner_name`: string | null
  - `owner_email`: string | null
  - `url`: string | null
  - `git_branch`: string | null
  - `ssh_key_id`: string | null
  - `public_discovery`: boolean | null
  - `type`: string | null

**Response:** `LLMPluginMarketplacePublic`

---

## DELETE `/api/v1/llm-plugins/marketplaces/{marketplace_id}`
**Delete Marketplace**

**Path parameters:**
- `marketplace_id`: uuid

**Response:** `Message`

---

## POST `/api/v1/llm-plugins/marketplaces/{marketplace_id}/sync`
**Sync Marketplace**

**Path parameters:**
- `marketplace_id`: uuid

**Response:** `LLMPluginMarketplacePublic`

---

## GET `/api/v1/llm-plugins/marketplaces/{marketplace_id}/entries`
**List Marketplace Entries**

**Path parameters:**
- `marketplace_id`: uuid

**Query parameters:**
- `snapshot_status`: string | null
- `search`: string | null
- `access`: string | null
- `waiting`: boolean, default: `False`
- `skip`: integer, default: `0`
- `limit`: integer, default: `50`

**Response:** `LLMPluginMarketplaceEntriesPublic`

---

## PUT `/api/v1/llm-plugins/marketplaces/{marketplace_id}/entries/access`
**Set Marketplace Entries Access**

**Path parameters:**
- `marketplace_id`: uuid

**Request body** (`PluginAccessBulkUpdate`):
  - `ids`: uuid[] (required)
  - `access`: "default" | "allowed" | "banned" (required)
  - `reason`: string | null

**Response:** `PluginAccessBulkResult`

---

## PUT `/api/v1/llm-plugins/marketplaces/{marketplace_id}/access-mode`
**Set Marketplace Access Mode**

**Path parameters:**
- `marketplace_id`: uuid

**Request body** (`MarketplaceAccessModeUpdate`):
  - `access_mode`: "allow_all" | "allowlist" (required)
  - `dry_run`: boolean

**Response:** `MarketplaceAccessModeResult`

---

## POST `/api/v1/llm-plugins/marketplaces/{marketplace_id}/snapshots/retry`
**Retry Marketplace Snapshots**

**Path parameters:**
- `marketplace_id`: uuid

**Query parameters:**
- `all`: boolean, default: `False`

**Response:** `PluginSnapshotRetryPublic`

---

## GET `/api/v1/llm-plugins/discover`
**Discover Plugins**

**Query parameters:**
- `search`: string | null
- `category`: string | null
- `plugin_type`: string | null
- `marketplace_id`: string | null
- `skip`: integer, default: `0`
- `limit`: integer, default: `30`

**Response:** `LLMPluginMarketplacePluginsPublic`

---

## GET `/api/v1/llm-plugins/plugins/{plugin_id}`
**Get Plugin**

**Path parameters:**
- `plugin_id`: uuid

**Response:** `LLMPluginMarketplacePluginPublic`

---

## PUT `/api/v1/llm-plugins/plugins/{plugin_id}/access`
**Set Plugin Access**

**Path parameters:**
- `plugin_id`: uuid

**Request body** (`PluginAccessUpdate`):
  - `access`: "default" | "allowed" | "banned" (required)
  - `reason`: string | null

**Response:** `LLMPluginMarketplacePluginPublic`

---

## GET `/api/v1/llm-plugins/plugins/{plugin_id}/skill-archive`
**Get Plugin Skill Archive**

**Path parameters:**
- `plugin_id`: uuid

**Query parameters:**
- `sha256`: string | null

---

## GET `/api/v1/llm-plugins/plugins/{plugin_id}/archive`
**Get Plugin Archive**

**Path parameters:**
- `plugin_id`: uuid

**Query parameters:**
- `sha256`: string | null

---

## GET `/api/v1/llm-plugins/env/plugins/{plugin_id}/archive`
**Get Env Plugin Archive**

**Path parameters:**
- `plugin_id`: uuid

**Query parameters:**
- `sha256`: string (required)

---

## GET `/api/v1/llm-plugins/plugins`
**Get Plugins By Ids**

**Query parameters:**
- `ids`: string (required)

**Response:** `LLMPluginMarketplacePluginsPublic`

---

## GET `/api/v1/llm-plugins/agents/{agent_id}/plugins`
**List Agent Plugins**

**Path parameters:**
- `agent_id`: uuid

**Response:** `AgentPluginLinksPublic`

---

## POST `/api/v1/llm-plugins/agents/{agent_id}/plugins`
**Install Agent Plugin**

**Path parameters:**
- `agent_id`: uuid

**Request body** (`AgentPluginLinkCreate`):
  - `plugin_id`: uuid (required)
  - `conversation_mode`: boolean
  - `building_mode`: boolean
  - `disabled`: boolean
  - `confirm_repositories`: PluginRepositoryConfirmation[]

**Response:** `PluginSyncResponse`

---

## GET `/api/v1/llm-plugins/agents/{agent_id}/plugins/install-preview`
**Preview Agent Plugin Install**

**Path parameters:**
- `agent_id`: uuid

**Query parameters:**
- `plugin_id`: uuid (required)

**Response:** `PluginInstallPreview`

---

## DELETE `/api/v1/llm-plugins/agents/{agent_id}/plugins/{link_id}`
**Uninstall Agent Plugin**

**Path parameters:**
- `agent_id`: uuid
- `link_id`: uuid

**Response:** `PluginSyncResponse`

---

## PUT `/api/v1/llm-plugins/agents/{agent_id}/plugins/{link_id}`
**Update Agent Plugin**

**Path parameters:**
- `agent_id`: uuid
- `link_id`: uuid

**Request body** (`AgentPluginLinkUpdate`):
  - `conversation_mode`: boolean | null
  - `building_mode`: boolean | null
  - `disabled`: boolean | null

**Response:** `PluginSyncResponse`

---

## POST `/api/v1/llm-plugins/agents/{agent_id}/plugins/{link_id}/upgrade`
**Upgrade Agent Plugin**

**Path parameters:**
- `agent_id`: uuid
- `link_id`: uuid

**Response:** `PluginSyncResponse`

---
