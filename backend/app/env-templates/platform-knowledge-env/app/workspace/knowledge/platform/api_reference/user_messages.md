# User Messages — API Reference

Auto-generated from OpenAPI spec. Tag: `user-messages`

## POST `/api/v1/messages/`
**Send User Message**

> Not available via `cinna api` (excluded_path).

**Request body** (`Body_user-messages-send_user_message`):
  - `payload`: string (required)
  - `files`: array | null

**Response:** `UserMessagePublic`

---

## GET `/api/v1/messages/`
**List User Messages**

> Not available via `cinna api` (excluded_path).

**Query parameters:**
- `box`: "inbox" | "sent" | "archived", default: `inbox`
- `updated_since`: string | null
- `updated_since_id`: string | null
- `skip`: integer | null
- `limit`: integer, default: `50`

**Response:** `UserMessagesPublic`

---

## GET `/api/v1/messages/mutes`
**List User Message Mutes**

> Not available via `cinna api` (excluded_path).

**Response:** `UserMessageMutesPublic`

---

## PUT `/api/v1/messages/mutes/{user_id}`
**Mute User**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `user_id`: uuid

**Response:** `Message`

---

## DELETE `/api/v1/messages/mutes/{user_id}`
**Unmute User**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `user_id`: uuid

**Response:** `Message`

---

## GET `/api/v1/messages/threads/{thread_id}`
**Get User Message Thread**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `thread_id`: uuid

**Response:** `UserMessageThreadPublic`

---

## GET `/api/v1/messages/drafts`
**List User Message Drafts**

> Not available via `cinna api` (excluded_path).

**Query parameters:**
- `status`: "pending" | "all", default: `pending`
- `session_id`: string | null
- `agent_message_id`: string | null
- `skip`: integer, default: `0`
- `limit`: integer, default: `50`

**Response:** `UserMessageDraftsPublic`

---

## GET `/api/v1/messages/drafts/{draft_id}`
**Get User Message Draft**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `draft_id`: uuid

**Response:** `UserMessageDraftPublic`

---

## PATCH `/api/v1/messages/drafts/{draft_id}`
**Update User Message Draft**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `draft_id`: uuid

**Request body** (`UserMessageDraftUpdate`):
  - `recipient_id`: string | null
  - `title`: string | null
  - `summary`: string | null
  - `body`: string | null
  - `remove_file_ids`: uuid[]

**Response:** `UserMessageDraftPublic`

---

## GET `/api/v1/messages/drafts/{draft_id}/files/{file_id}`
**Download User Message Draft File**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `draft_id`: uuid
- `file_id`: uuid

---

## POST `/api/v1/messages/drafts/{draft_id}/send`
**Send User Message Draft**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `draft_id`: uuid

**Request body** (`UserMessageDraftSend`):
  - `recipient_id`: string | null
  - `title`: string | null
  - `summary`: string | null
  - `body`: string | null
  - `remove_file_ids`: uuid[]
  - `client_ref`: string (required)

**Response:** `UserMessageDraftSent`

---

## POST `/api/v1/messages/drafts/{draft_id}/decline`
**Decline User Message Draft**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `draft_id`: uuid

**Response:** `UserMessageDraftPublic`

---

## GET `/api/v1/messages/{message_id}`
**Get User Message**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `message_id`: uuid

**Response:** `UserMessagePublic`

---

## PATCH `/api/v1/messages/{message_id}`
**Update User Message**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `message_id`: uuid

**Request body** (`UserMessageUpdate`):
  - `read`: boolean | null
  - `handled`: boolean | null
  - `archived`: boolean | null

**Response:** `UserMessagePublic`

---

## DELETE `/api/v1/messages/{message_id}`
**Delete User Message**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `message_id`: uuid

**Response:** `Message`

---

## GET `/api/v1/messages/{message_id}/files/{file_id}`
**Download User Message File**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `message_id`: uuid
- `file_id`: uuid

---

## POST `/api/v1/messages/{message_id}/open`
**Open User Message**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `message_id`: uuid

**Request body** (`UserMessageOpen`):
  - `agent_id`: uuid (required)
  - `session_id`: string | null

**Response:** `UserMessageOpened`

---

## POST `/api/v1/messages/{message_id}/task`
**Make Task From User Message**

> Not available via `cinna api` (excluded_path).

**Path parameters:**
- `message_id`: uuid

**Request body** (`UserMessageMakeTask`):
  - `agent_id`: uuid (required)

**Response:** `InputTaskPublic`

---
