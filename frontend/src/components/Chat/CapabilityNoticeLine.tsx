import {
  CheckCircle2,
  CircleSlash,
  Info,
  type LucideIcon,
  Undo2,
  XCircle,
} from "lucide-react"

import { RowInfo } from "@/components/Common/ListRow"
import type { CapabilitySystemNotice } from "@/utils/capabilities"

const CINNA_PREFIX = "[Cinna] "

const NOTICE: Record<
  string,
  { icon: LucideIcon; tone: string; sentence: (title: string) => string }
> = {
  ready: {
    icon: CheckCircle2,
    tone: "text-success",
    sentence: (t) => `Told the agent: ${t} is installed`,
  },
  failed: {
    icon: XCircle,
    tone: "text-destructive",
    sentence: (t) => `Told the agent: installing ${t} failed`,
  },
  dismissed: {
    icon: CircleSlash,
    tone: "text-muted-foreground",
    sentence: (t) => `Told the agent: you dismissed ${t}`,
  },
  undone: {
    icon: Undo2,
    tone: "text-muted-foreground",
    sentence: (t) => `Told the agent: ${t} was removed`,
  },
}

/** Per-action wording of the ready and failed lines (UI spec S5). */
const ACTION_SENTENCE: Record<string, (title: string) => string> = {
  "ready:use_in_chat": (t) => `Told the agent: you shared ${t}`,
  "ready:delegate": (t) => `Told the agent: you delegated the work to ${t}`,
  "ready:install_agent": (t) =>
    `Told the agent: ${t} is installed as a new agent`,
  "ready:connect": (t) => `Told the agent: ${t} is connected`,
  "failed:delegate": (t) => `Told the agent: delegating to ${t} failed`,
  "failed:install_agent": (t) =>
    `Told the agent: installing ${t} as a new agent failed`,
  "failed:connect": (t) => `Told the agent: connecting ${t} failed`,
}

/**
 * S3 — the continuation the platform sent the agent after a proposal ended.
 * It is a user-role message, but the user did not write it, so it reads as a
 * status line rather than a bubble. The sentence comes from `system_notice`,
 * keyed by (state, action); a notice with no or an unknown action keeps v1;
 * the message itself (addressed to the agent) sits behind the info glyph.
 */
export function CapabilityNoticeLine({
  notice,
  content,
}: {
  notice: CapabilitySystemNotice
  content: string
}) {
  const known = notice.state ? NOTICE[notice.state] : undefined
  const title = notice.title || "the item"
  const Icon = known?.icon ?? Info
  // An MCP row also stores action "connect", but its continuation keeps the
  // v1 install wording; the per-action connect lines apply to agent rows only.
  // Older rows carry no item_kind and fall back to v1 for "connect".
  const byAction =
    notice.action &&
    notice.state &&
    (notice.action !== "connect" || notice.item_kind === "agent")
      ? ACTION_SENTENCE[`${notice.state}:${notice.action}`]
      : undefined
  const sentence = known
    ? (byAction ?? known.sentence)(title)
    : content.startsWith(CINNA_PREFIX)
      ? content.slice(CINNA_PREFIX.length)
      : content

  return (
    <div className="my-4 flex justify-center">
      <div className="max-w-2xl min-w-0">
        <div className="flex min-w-0 items-center gap-2 rounded-lg bg-muted/60 px-4 py-2 text-sm text-muted-foreground">
          <Icon
            className={`h-4 w-4 shrink-0 ${known?.tone ?? "text-muted-foreground"}`}
          />
          <span className="min-w-0 truncate">{sentence}</span>
          {known && content && (
            <span className="flex shrink-0">
              <RowInfo facts={[`Sent to the agent: ${content}`]} />
            </span>
          )}
        </div>
      </div>
    </div>
  )
}
