# Agent Messages — API Reference

Auto-generated from OpenAPI spec. Tag: `agent-messages`

## POST `/api/v1/agent/messages/drafts`
**Agent Create Message Draft**

**Request body** (`AgentMessageDraftCreate`):
  - `title`: string (required)
  - `summary`: string (required)
  - `body`: string (required)
  - `to`: string (required)
  - `session_id`: uuid (required)
  - `files`: string[]
  - `reply_to`: string | null

**Response:** `UserMessageDraftCreated`

---
