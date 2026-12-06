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

/**
 * S3 — the continuation the platform sent the agent after a proposal ended.
 * It is a user-role message, but the user did not write it, so it reads as a
 * status line rather than a bubble. The sentence comes from `system_notice`;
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
  const title = notice.title || "the addon"
  const Icon = known?.icon ?? Info
  const sentence = known
    ? known.sentence(title)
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
