# Agent Capabilities — API Reference

Auto-generated from OpenAPI spec. Tag: `agent-capabilities`

## POST `/api/v1/agent/capabilities/search`
**Agent Capabilities Search**

**Request body** (`AgentCapabilitySearchRequest`):
  - `session_id`: uuid (required)
  - `q`: string (required)
  - `kinds`: array | null
  - `limit`: integer

---

## POST `/api/v1/agent/capabilities/propose`
**Agent Capabilities Propose**

**Request body** (`AgentCapabilityProposeRequest`):
  - `session_id`: uuid (required)
  - `ref`: string (required)
  - `reason`: string (required)
  - `brief`: string | null

---
