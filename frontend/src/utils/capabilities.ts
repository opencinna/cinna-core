/**
 * Capability discovery — the client half of the proposal contract.
 *
 * Everything the card, its provider and the continuation status line agree
 * on: which tool events are proposals, the per-code sentences, the glyph for
 * each kind and content type, and the query key. Nothing here decides policy
 * or trust: `can_remember_source` and `can_undo` come from the server.
 */
import type { QueryClient } from "@tanstack/react-query"
import {
  Bot,
  Globe,
  GraduationCap,
  Library,
  type LucideIcon,
  Plug,
  Puzzle,
  ShieldCheck,
  SquareSlash,
  Webhook,
} from "lucide-react"

import type {
  CapabilityAdd,
  CapabilityItem,
  CapabilityProposalPublic,
  CapabilityProposalsPublic,
  CapabilitySource,
} from "@/client"

/** The engine forms of the `capabilities_propose` tool (Claude Code, OpenCode). */
export const CAPABILITY_PROPOSE_TOOLS = new Set([
  "mcp__cinna__capabilities_propose",
  "cinna_capabilities_propose",
])

export function isCapabilityProposeTool(toolName: string | undefined): boolean {
  return !!toolName && CAPABILITY_PROPOSE_TOOLS.has(toolName.toLowerCase())
}

export function capabilityProposalsQueryKey(sessionId: string) {
  return ["capability-proposals", sessionId] as const
}

export const TRUSTED_SOURCES_QUERY_KEY = ["trusted-sources"] as const

/** Replace (or append) one proposal in the session's cached list, unless the cached row is newer. */
export function putCapabilityProposal(
  queryClient: QueryClient,
  proposal: CapabilityProposalPublic,
): void {
  queryClient.setQueryData<CapabilityProposalsPublic>(
    capabilityProposalsQueryKey(proposal.session_id),
    (prev) => {
      if (!prev) return prev
      const at = prev.data.findIndex((p) => p.id === proposal.id)
      if (at === -1) {
        return { data: [...prev.data, proposal], count: prev.count + 1 }
      }
      // A response can land after the event that already moved the proposal
      // on; both carry the server's `updated_at` (same serializer), so the
      // newer row wins whichever arrives last.
      if (prev.data[at].updated_at > proposal.updated_at) return prev
      const data = prev.data.slice()
      data[at] = proposal
      return { ...prev, data }
    },
  )
}

export const KIND_ICON: Record<CapabilityItem["kind"], LucideIcon> = {
  plugin: Puzzle,
  skill: GraduationCap,
  mcp: Plug,
}

export const KIND_WORD: Record<CapabilityItem["kind"], string> = {
  plugin: "Plugin",
  skill: "Skill",
  mcp: "MCP server",
}

export const ADD_ICON: Record<CapabilityAdd["type"], LucideIcon> = {
  skill: GraduationCap,
  command: SquareSlash,
  agent: Bot,
  mcp_server: Plug,
  hooks: Webhook,
}

export const ADD_WORD: Record<CapabilityAdd["type"], string> = {
  skill: "skill",
  command: "command",
  agent: "agent",
  mcp_server: "MCP server",
  hooks: "hooks",
}

export const TRUST_GLYPH: Record<
  CapabilitySource["trust"],
  { icon: LucideIcon; label: string }
> = {
  admin: { icon: ShieldCheck, label: "Curated by your administrator" },
  catalog: {
    icon: Library,
    label: "Published to this instance's skills catalog",
  },
  public: {
    icon: Globe,
    label: "From a public directory, not reviewed on this instance",
  },
}

const REFUSAL_SENTENCE: Record<string, string> = {
  not_found: "No longer available from a source you can use.",
  not_allowed: "Not allowed by this server's addon policy.",
  not_runnable: "Can't run in the cloud environment.",
  already_installed: "Already installed and set up on this agent.",
  conversation_mode: "Proposals work only in building mode.",
  limit: "Too many open proposals in this session.",
  disabled: "Agent proposals are turned off on this server.",
}

export function refusalSentence(code: string | undefined): string {
  return (code && REFUSAL_SENTENCE[code]) || "Not proposed."
}

const STEP_LABEL: Record<string, string> = {
  wait_turn: "Waiting for the agent's turn to end",
  link: "Adding to the agent",
  credentials: "Preparing credentials",
  env_sync: "Updating the agent's environment",
  connect: "Connecting",
}

export function stepLabel(step: string): string {
  return STEP_LABEL[step] || step
}

/** How many sign-ins the user skipped (0 when none), from the install outcome. */
export function skippedSigninCount(proposal: CapabilityProposalPublic): number {
  const outcome = proposal.outcome
  if (!outcome?.signin_skipped) return 0
  const credentials = Array.isArray(outcome.credentials)
    ? (outcome.credentials as Array<{ status?: unknown } | null>)
    : []
  const notConnected = credentials.filter(
    (c) => c?.status !== "connected",
  ).length
  return Math.max(notConnected, 1)
}

/** `system_notice` on a continuation message (plan §4, §10.5). */
export interface CapabilitySystemNotice {
  kind: "capability_proposal"
  proposal_id?: string
  state?: string
  title?: string
}

export function capabilityNotice(
  metadata: Record<string, unknown> | null | undefined,
): CapabilitySystemNotice | null {
  const notice = metadata?.system_notice
  if (
    notice &&
    typeof notice === "object" &&
    (notice as { kind?: unknown }).kind === "capability_proposal"
  ) {
    return notice as CapabilitySystemNotice
  }
  return null
}
