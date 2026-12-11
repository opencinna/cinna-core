# Github — API Reference

Auto-generated from OpenAPI spec. Tag: `github`

## GET `/api/v1/github/status`
**Get Github Status**

**Response:** `GitHubStatusPublic`

---

## POST `/api/v1/github/refresh`
**Refresh Github Status**

**Response:** `GitHubStatusPublic`

---

## POST `/api/v1/github/device`
**Start Github Sign In**

**Response:** `GitHubDeviceFlowPublic`

---

## GET `/api/v1/github/device/{flow_id}`
**Poll Github Sign In**

**Path parameters:**
- `flow_id`: uuid

**Response:** `GitHubDeviceStatePublic`

---

## DELETE `/api/v1/github/device/{flow_id}`
**Cancel Github Sign In**

**Path parameters:**
- `flow_id`: uuid

---

## DELETE `/api/v1/github/account`
**Sign Out Of Github**

---

## GET `/api/v1/github/repositories`
**List Github Repositories**

**Query parameters:**
- `owner`: string | null
- `q`: string | null
- `cursor`: string | null

**Response:** `GitHubRepositoriesPublic`

---
