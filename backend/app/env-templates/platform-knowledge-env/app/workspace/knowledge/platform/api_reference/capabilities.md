# Capabilities — API Reference

Auto-generated from OpenAPI spec. Tag: `capabilities`

## GET `/api/v1/capabilities/search`
**Search Capabilities**

**Query parameters:**
- `q`: string (required)
- `kinds`: string | null
- `agent_id`: string | null
- `runs_on`: "cloud" | "desktop", default: `cloud`
- `limit`: integer, default: `10`

**Response:** `CapabilitySearchPublic`

---

## GET `/api/v1/capabilities/resolve`
**Resolve Capability**

**Query parameters:**
- `ref`: string (required)
- `agent_id`: string | null
- `runs_on`: "cloud" | "desktop", default: `cloud`

**Response:** `CapabilityRow`

---

## GET `/api/v1/capabilities/proposals`
**List Capability Proposals**

**Query parameters:**
- `session_id`: uuid (required)

**Response:** `CapabilityProposalsPublic`

---

## GET `/api/v1/capabilities/proposals/{proposal_id}`
**Get Capability Proposal**

**Path parameters:**
- `proposal_id`: uuid

**Response:** `CapabilityProposalPublic`

---

## POST `/api/v1/capabilities/proposals/{proposal_id}/install`
**Install Capability Proposal**

**Path parameters:**
- `proposal_id`: uuid


---

## POST `/api/v1/capabilities/proposals/{proposal_id}/dismiss`
**Dismiss Capability Proposal**

**Path parameters:**
- `proposal_id`: uuid

**Response:** `CapabilityProposalPublic`

---

## POST `/api/v1/capabilities/proposals/{proposal_id}/retry`
**Retry Capability Proposal**

**Path parameters:**
- `proposal_id`: uuid

**Response:** `CapabilityProposalPublic`

---

## POST `/api/v1/capabilities/proposals/{proposal_id}/skip-signin`
**Skip Signin Capability Proposal**

**Path parameters:**
- `proposal_id`: uuid

**Response:** `CapabilityProposalPublic`

---

## POST `/api/v1/capabilities/proposals/{proposal_id}/refresh`
**Refresh Capability Proposal**

**Path parameters:**
- `proposal_id`: uuid

**Response:** `CapabilityProposalPublic`

---

## POST `/api/v1/capabilities/proposals/{proposal_id}/undo`
**Undo Capability Proposal**

**Path parameters:**
- `proposal_id`: uuid

**Response:** `CapabilityProposalPublic`

---

## GET `/api/v1/capabilities/trusted-sources`
**List Trusted Sources**

**Query parameters:**
- `agent_id`: string | null

**Response:** `CapabilitySourceTrustsPublic`

---

## POST `/api/v1/capabilities/trusted-sources`
**Create Trusted Source**

**Request body** (`CapabilitySourceTrustCreate`):
  - `scope`: "agent" | "user" (required)
  - `agent_id`: string | null
  - `source_id`: string (required)

**Response:** `CapabilitySourceTrustPublic`

---

## DELETE `/api/v1/capabilities/trusted-sources/{trust_id}`
**Delete Trusted Source**

**Path parameters:**
- `trust_id`: uuid

---
