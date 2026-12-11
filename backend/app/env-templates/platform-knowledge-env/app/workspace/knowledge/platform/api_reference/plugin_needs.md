# Plugin Needs — API Reference

Auto-generated from OpenAPI spec. Tag: `plugin-needs`

## GET `/api/v1/agents/{agent_id}/plugin-needs`
**Get Plugin Needs**

**Path parameters:**
- `agent_id`: uuid

**Response:** `AgentPluginNeedsPublic`

---

## PUT `/api/v1/agents/{agent_id}/plugin-needs/{link_id}/repositories/{role}`
**Set Plugin Repository**

**Path parameters:**
- `agent_id`: uuid
- `link_id`: uuid
- `role`: string

**Request body** (`PluginRepositoryBind`):
  - `url`: string | null (required)
  - `access`: string | null

**Response:** `PluginNeedsItem`

---

## POST `/api/v1/agents/{agent_id}/plugin-needs/{link_id}/mcp/{server}/sign-in`
**Start Plugin Mcp Sign In**

**Path parameters:**
- `agent_id`: uuid
- `link_id`: uuid
- `server`: string

**Response:** `PluginMcpSignInPublic`

---

## DELETE `/api/v1/agents/{agent_id}/plugin-needs/{link_id}/mcp/{server}/sign-in`
**End Plugin Mcp Sign In**

**Path parameters:**
- `agent_id`: uuid
- `link_id`: uuid
- `server`: string

---

## POST `/api/v1/agents/{agent_id}/plugin-needs/allow-again`
**Allow Plugin Sign Ins Again**

**Path parameters:**
- `agent_id`: uuid

**Response:** `AgentPluginNeedsPublic`

---
