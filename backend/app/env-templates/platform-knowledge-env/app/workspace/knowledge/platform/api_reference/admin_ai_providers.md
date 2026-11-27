# Admin Ai Providers — API Reference

Auto-generated from OpenAPI spec. Tag: `admin-ai-providers`

## GET `/api/v1/admin/ai-providers/adapters`
**List Provider Adapters**

> Not available via `cinna api` (excluded_path).

**Response:** `ProviderAdaptersPublic`

---

## GET `/api/v1/admin/ai-providers/`
**List Ai Providers**

> Not available via `cinna api` (excluded_path).

---

## POST `/api/v1/admin/ai-providers/`
**Create Ai Provider**

> Not available via `cinna api` (excluded_path).

**Request body** (`AIProviderCreate`):
  - `name`: string (required)
  - `kind`: AIProviderKind (required)
  - `type`: AIProviderType (required)
  - `secret`: string (required)
  - `chat_only`: boolean | null
  - `config`: AIProviderConfigInput
  - `base_url`: string | null
  - `model`: string | null
  - `auto_provision_roles`: string[]
  - `set_as_default`: boolean
  - `set_user_sdk_defaults`: boolean
  - `sdk_default_modes`: string[]
  - `default_model`: string | null
  - `available_models`: array | null
  - `model_override_conversation`: string | null
  - `model_override_building`: string | null
  - `expiry_notification_date`: string | null
  - `target_user_ids`: uuid[]

**Response:** `AIProviderPublic`

---

## GET `/api/v1/admin/ai-providers/{provider_id}`
**Get Ai Provider**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `provider_id`: uuid

**Response:** `AIProviderPublic`

---

## PATCH `/api/v1/admin/ai-providers/{provider_id}`
**Update Ai Provider**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `provider_id`: uuid

**Request body** (`AIProviderUpdate`):
  - `name`: string | null
  - `config`: AIProviderConfigInput | null
  - `chat_only`: boolean | null
  - `base_url`: string | null
  - `model`: string | null
  - `auto_provision_roles`: array | null
  - `set_as_default`: boolean | null
  - `set_user_sdk_defaults`: boolean | null
  - `sdk_default_modes`: array | null
  - `default_model`: string | null
  - `available_models`: array | null
  - `model_override_conversation`: string | null
  - `model_override_building`: string | null
  - `expiry_notification_date`: string | null

**Response:** `AIProviderPublic`

---

## DELETE `/api/v1/admin/ai-providers/{provider_id}`
**Delete Ai Provider**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `provider_id`: uuid

**Query parameters:**
- `force`: boolean, default: `False`

**Response:** `Message`

---

## POST `/api/v1/admin/ai-providers/{provider_id}/verify`
**Verify Ai Provider**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `provider_id`: uuid

**Response:** `AIProviderVerifyResult`

---

## POST `/api/v1/admin/ai-providers/{provider_id}/grant`
**Grant Ai Provider**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `provider_id`: uuid

**Request body** (`AIProviderGrant`):
  - `user_ids`: uuid[] (required)

**Response:** `AIProviderGrantResult`

---

## POST `/api/v1/admin/ai-providers/{provider_id}/rotate-key`
**Rotate Ai Provider Key**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `provider_id`: uuid

**Request body** (`AIProviderRotateKey`):
  - `api_key`: string (required)

**Response:** `AIProviderPublic`

---

## POST `/api/v1/admin/ai-providers/{provider_id}/apply-to-existing`
**Apply Ai Provider To Existing**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `provider_id`: uuid

**Query parameters:**
- `dry_run`: boolean, default: `False`

**Response:** `ManagedAICredentialApplyResult`

---
