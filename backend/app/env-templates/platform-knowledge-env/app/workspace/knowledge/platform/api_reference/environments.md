# Environments — API Reference

Auto-generated from OpenAPI spec. Tag: `environments`

## GET `/api/v1/environments/{id}`
**Get Environment**

**Path parameters:**
- `id`: uuid

**Response:** `AgentEnvironmentPublic`

---

## PATCH `/api/v1/environments/{id}`
**Update Environment**

**Path parameters:**
- `id`: uuid

**Request body** (`AgentEnvironmentUpdate`):
  - `instance_name`: string | null
  - `config`: object | null

**Response:** `AgentEnvironmentPublic`

---

## DELETE `/api/v1/environments/{id}`
**Delete Environment**

**Path parameters:**
- `id`: uuid

**Response:** `Message`

---

## POST `/api/v1/environments/{id}/usage-intent`
**Register Environment Usage Intent**

**Path parameters:**
- `id`: uuid

**Response:** `UsageIntentResponse`

---

## POST `/api/v1/environments/{id}/reconfigure`
**Reconfigure Environment**

**Path parameters:**
- `id`: uuid

**Request body** (`AgentEnvironmentReconfigure`):
  - `agent_sdk_conversation`: string | null
  - `agent_sdk_building`: string | null
  - `model_override_conversation`: string | null
  - `model_override_building`: string | null
  - `use_default_ai_credentials`: boolean
  - `conversation_ai_credential_id`: string | null
  - `building_ai_credential_id`: string | null
  - `rebuild`: boolean

**Response:** `AgentEnvironmentPublic`

---

## POST `/api/v1/environments/{id}/start`
**Start Environment**

**Path parameters:**
- `id`: uuid

**Response:** `Message`

---

## POST `/api/v1/environments/{id}/stop`
**Stop Environment**

**Path parameters:**
- `id`: uuid

**Response:** `Message`

---

## POST `/api/v1/environments/{id}/suspend`
**Suspend Environment**

**Path parameters:**
- `id`: uuid

**Response:** `Message`

---

## POST `/api/v1/environments/{id}/restart`
**Restart Environment**

**Path parameters:**
- `id`: uuid

**Response:** `Message`

---

## POST `/api/v1/environments/{id}/rebuild`
**Rebuild Environment**

**Path parameters:**
- `id`: uuid

**Response:** `Message`

---

## GET `/api/v1/environments/{id}/status`
**Get Environment Status**

**Path parameters:**
- `id`: uuid

**Response:** `object`

---

## GET `/api/v1/environments/{id}/health`
**Check Environment Health**

**Path parameters:**
- `id`: uuid

**Response:** `object`

---

## GET `/api/v1/environments/{id}/logs`
**Get Environment Logs**

**Path parameters:**
- `id`: uuid

**Query parameters:**
- `lines`: integer, default: `100`

**Response:** `object`

---

## GET `/api/v1/environments/{environment_id}/action-logs`
**Get Environment Action Logs**

**Path parameters:**
- `environment_id`: uuid

**Query parameters:**
- `skip`: integer, default: `0`
- `limit`: integer, default: `50`
- `roots_only`: boolean, default: `False`
- `include_noise`: boolean, default: `True`

**Response:** `AgentEnvActionLogsPublic`

---

## GET `/api/v1/environments/{environment_id}/action-logs/{log_id}`
**Get Environment Action Log Detail**

**Path parameters:**
- `environment_id`: uuid
- `log_id`: uuid

**Response:** `AgentEnvActionLogDetailPublic`

---

## POST `/api/v1/environments/{id}/workspace-files-changed`
**Workspace Files Changed**

**Path parameters:**
- `id`: uuid


**Response:** `Message`

---

## POST `/api/v1/environments/{id}/prompt-file-changed`
**Prompt File Changed**

**Path parameters:**
- `id`: uuid

**Response:** `Message`

---

## POST `/api/v1/environments/{id}/agent-api-reloaded`
**Agent Api Reloaded**

**Path parameters:**
- `id`: uuid

**Response:** `Message`

---
