import { Info, type LucideIcon } from "lucide-react"
import type { ReactNode } from "react"

import { RowInfo } from "@/components/Common/ListRow"

export const CINNA_PREFIX = "[Cinna] "

/** A `[Cinna]` continuation's own text, without its prefix. */
export function withoutCinnaPrefix(content: string): string {
  return content.startsWith(CINNA_PREFIX)
    ? content.slice(CINNA_PREFIX.length)
    : content
}

/**
 * The frame of a platform notice in a chat: a user-role message the user did
 * not write (the platform telling the agent an outcome), so it reads as a
 * centred status line rather than a bubble. The message itself, addressed to
 * the agent, sits behind the info glyph when the line is a known one.
 */
export function NoticeLine({
  icon: Icon = Info,
  tone = "text-muted-foreground",
  sentence,
  link,
  content,
}: {
  icon?: LucideIcon
  tone?: string
  sentence: string
  /** One plain link after the sentence. */
  link?: ReactNode
  /** What the agent was sent; shown behind `Info` when given. */
  content?: string
}) {
  return (
    <div className="my-4 flex justify-center">
      <div className="max-w-2xl min-w-0">
        <div className="flex min-w-0 items-center gap-2 rounded-lg bg-muted/60 px-4 py-2 text-sm text-muted-foreground">
          <Icon className={`h-4 w-4 shrink-0 ${tone}`} />
          <span className="min-w-0 truncate">{sentence}</span>
          {link && <span className="shrink-0">{link}</span>}
          {content && (
            <span className="flex shrink-0">
              <RowInfo facts={[`Sent to the agent: ${content}`]} />
            </span>
          )}
        </div>
      </div>
    </div>
  )
}
