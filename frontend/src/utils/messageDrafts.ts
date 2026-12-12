/**
 * Message drafts in a chat — the client half of plan §3.4 and §4.4: which
 * tool events are `messages_send` calls, which draft each call made, and the
 * `[Cinna]` notice the platform posts once a draft is decided.
 */

/** Exact engine names (Claude Code, OpenCode); a suffix would catch other MCP servers. */
export const MESSAGES_SEND_TOOLS = new Set([
  "mcp__cinna__messages_send",
  "cinna_messages_send",
])

export function isMessagesSendTool(toolName: string | undefined): boolean {
  return !!toolName && MESSAGES_SEND_TOOLS.has(toolName.toLowerCase())
}

/** The draft-time normalisation of a title: trimmed, inner whitespace collapsed. */
export function normaliseDraftTitle(title: string): string {
  return title.trim().replace(/\s+/g, " ")
}

export interface DraftCallMatch<T> {
  /** One entry per call, in call order; `null` when the call made no draft. */
  byCall: (T | null)[]
  /** Drafts no call claimed; shown after the last call. */
  leftovers: T[]
}

/**
 * §3.4's rule over one agent message's drafts in `created_at` order. Pass 1:
 * each call, in order, takes the first unmatched draft whose `call_title`
 * equals the call's normalised input title. Pass 2: each call still without a
 * draft takes the oldest remaining one. Leftovers follow the last call.
 */
export function matchDraftsToCalls<
  T extends { call_title: string; created_at: string },
>(drafts: T[], callTitles: (string | undefined)[]): DraftCallMatch<T> {
  const pool = [...drafts].sort((a, b) =>
    a.created_at < b.created_at ? -1 : a.created_at > b.created_at ? 1 : 0,
  )
  const used = new Set<number>()
  const byCall: (T | null)[] = callTitles.map(() => null)
  callTitles.forEach((title, call) => {
    if (title === undefined) return
    const wanted = normaliseDraftTitle(title)
    const at = pool.findIndex(
      (draft, i) => !used.has(i) && draft.call_title === wanted,
    )
    if (at === -1) return
    used.add(at)
    byCall[call] = pool[at]
  })
  byCall.forEach((taken, call) => {
    if (taken) return
    const at = pool.findIndex((_, i) => !used.has(i))
    if (at === -1) return
    used.add(at)
    byCall[call] = pool[at]
  })
  return { byCall, leftovers: pool.filter((_, i) => !used.has(i)) }
}

/** `system_notice` on the continuation posted after a draft is decided (§4.4). */
export interface MessageDraftSystemNotice {
  kind: "message_draft"
  draft_id?: string
  state?: string
  title?: string
  /** Set for `sent` only. */
  message_id?: string | null
}

export function messageDraftNotice(
  metadata: Record<string, unknown> | null | undefined,
): MessageDraftSystemNotice | null {
  const notice = metadata?.system_notice
  if (
    notice &&
    typeof notice === "object" &&
    (notice as { kind?: unknown }).kind === "message_draft"
  ) {
    return notice as MessageDraftSystemNotice
  }
  return null
}
