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
  BookOpen,
  Bot,
  Globe,
  GraduationCap,
  Library,
  type LucideIcon,
  Plug,
  Puzzle,
  ShieldCheck,
  SquareSlash,
  User,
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
  knowledge: BookOpen,
  agent: Bot,
}

export const KIND_WORD: Record<CapabilityItem["kind"], string> = {
  plugin: "Plugin",
  skill: "Skill",
  mcp: "MCP server",
  knowledge: "Knowledge article",
  agent: "Agent",
}

/**
 * Which card a proposal renders as (UI spec S1). Dispatch reads the server's
 * `kind`, `item.agent.sub_kind` and `actions` only — never the tool input.
 */
export type CardVariant = "addon" | "knowledge" | "agent" | "generic"

/** The actions this client can run from a button. `open` is the title link. */
export type PrimaryAction =
  | "install"
  | "connect"
  | "use_in_chat"
  | "delegate"
  | "install_agent"

const PRIMARY_ACTIONS: ReadonlySet<string> = new Set<PrimaryAction>([
  "install",
  "connect",
  "use_in_chat",
  "delegate",
  "install_agent",
])

const KNOWN_ACTIONS: ReadonlySet<string> = new Set([...PRIMARY_ACTIONS, "open"])

const AGENT_SUB_KINDS: ReadonlySet<string> = new Set([
  "own_agent",
  "discoverable_agent",
  "catalog_agent",
])

export type AgentSubKind = NonNullable<CapabilityItem["agent"]>["sub_kind"]

export function agentSubKind(
  proposal: CapabilityProposalPublic,
): AgentSubKind | undefined {
  const subKind = proposal.item?.agent?.sub_kind
  return subKind && AGENT_SUB_KINDS.has(subKind) ? subKind : undefined
}

export function cardVariant(proposal: CapabilityProposalPublic): CardVariant {
  const kind = proposal.item?.kind || proposal.kind
  let variant: CardVariant
  if (kind === "plugin" || kind === "skill" || kind === "mcp") {
    variant = "addon"
  } else if (kind === "knowledge") {
    variant = "knowledge"
  } else if (kind === "agent" && (agentSubKind(proposal) || !proposal.item)) {
    // No item (a not_found refusal) has no sub_kind; the ref prefix still says agent.
    variant = "agent"
  } else {
    return "generic"
  }
  // A newer server may offer only actions this client cannot run.
  if (
    proposal.state === "proposed" &&
    !(proposal.actions ?? []).some((a) => KNOWN_ACTIONS.has(a))
  ) {
    return "generic"
  }
  return variant
}

/** The action the card's primary button runs: the first runnable one offered. */
export function primaryAction(
  proposal: CapabilityProposalPublic,
): PrimaryAction | undefined {
  return (proposal.actions ?? []).find((a): a is PrimaryAction =>
    PRIMARY_ACTIONS.has(a),
  )
}

/** The primary button's label is keyed by action, not kind (UI spec S1). */
export const ACTION_LABEL: Record<PrimaryAction, string> = {
  install: "Install",
  connect: "Connect",
  use_in_chat: "Use in this chat",
  delegate: "Delegate",
  install_agent: "Install as new agent",
}

export const ACTION_PENDING_LABEL: Record<PrimaryAction, string> = {
  install: "Starting install…",
  connect: "Connecting…",
  use_in_chat: "Sharing…",
  delegate: "Delegating…",
  install_agent: "Installing…",
}

/** Fallback title (`||`: an empty title arrives as ""). */
export const VARIANT_TITLE: Record<CardVariant, string> = {
  addon: "Addon proposal",
  knowledge: "Knowledge article",
  agent: "Agent",
  generic: "Proposal",
}

/** The card's group label prefix. */
export const VARIANT_LABEL: Record<CardVariant, string> = {
  addon: "Addon proposal",
  knowledge: "Knowledge proposal",
  agent: "Agent proposal",
  generic: "Proposal",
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
  own: { icon: User, label: "Your own agent" },
  public: {
    icon: Globe,
    label: "From a public directory, not reviewed on this instance",
  },
}

/**
 * The trust glyph on the source line, kind-aware: own and shared agent rows
 * get none (their `catalog` trust is a server classification, and "published
 * to the catalog" would be false for them).
 */
export function trustGlyph(
  item: CapabilityItem,
): { icon: LucideIcon; label: string } | null {
  if (item.kind === "agent") {
    return item.agent?.sub_kind === "catalog_agent"
      ? {
          icon: Library,
          label: "Published to this instance's agent catalog",
        }
      : null
  }
  return TRUST_GLYPH[item.source.trust] ?? null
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

/** Per-kind overrides of the v1 sentences, keyed `<code>:<kind or sub_kind>`. */
const REFUSAL_OVERRIDE: Record<string, string> = {
  "already_installed:discoverable_agent": "Already connected to this agent.",
  "already_installed:catalog_agent": "You already have this agent.",
  "not_found:knowledge": "This article is gone or no longer shared with you.",
  "not_found:agent": "This agent is no longer available to you.",
}

export function refusalSentence(
  code: string | undefined,
  kind?: string,
  subKind?: string,
): string {
  if (!code) return "Not proposed."
  return (
    (subKind && REFUSAL_OVERRIDE[`${code}:${subKind}`]) ||
    (kind && REFUSAL_OVERRIDE[`${code}:${kind}`]) ||
    REFUSAL_SENTENCE[code] ||
    "Not proposed."
  )
}

const FAILED_VERB: Record<string, string> = {
  delegate: "Delegating",
  install_agent: "Installing the agent",
  connect: "Connecting",
}

/** The failed line of a knowledge or agent card (v1 wording stays for addons). */
export function failedSentence(proposal: CapabilityProposalPublic): string {
  if (proposal.error?.code === "interrupted") {
    return "The action was interrupted."
  }
  const verb = proposal.action ? FAILED_VERB[proposal.action] : undefined
  return (
    proposal.error?.message || (verb ? `${verb} failed.` : "The action failed.")
  )
}

const STEP_LABEL: Record<string, string> = {
  wait_turn: "Waiting for the agent's turn to end",
  link: "Adding to the agent",
  credentials: "Preparing credentials",
  env_sync: "Updating the agent's environment",
  connect: "Connecting",
  handover: "Creating the task",
  create_agent: "Installing the agent",
}

export function stepLabel(step: string): string {
  return STEP_LABEL[step] || step
}

/** A string field of a proposal's `outcome`, or undefined. */
export function outcomeString(
  proposal: CapabilityProposalPublic,
  key: string,
): string | undefined {
  const value = proposal.outcome?.[key]
  return typeof value === "string" && value ? value : undefined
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
  /** The action that ran (P2); absent on v1 notices. */
  action?: string
  title?: string
  /** The proposal's kind (plugin|skill|mcp|knowledge|agent); absent on older rows. */
  item_kind?: string | null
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
