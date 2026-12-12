import { Mail, XCircle } from "lucide-react"
import { useEffect, useRef } from "react"

import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import { useMessageDrafts } from "@/components/Messages/messageDraftQueries"
import { Skeleton } from "@/components/ui/skeleton"
import { cn } from "@/lib/utils"
import { matchDraftsToCalls } from "@/utils/messageDrafts"
import { CARD_CLASS, StatusLine } from "./CapabilityCardParts"
import { useComponentRefChat } from "./componentRefContext"
import { MessageDraftCard } from "./MessageDraftCard"

interface MessageDraftBlockProps {
  /** The agent message holding the tool event; unknown while it streams. */
  messageId?: string
  /** This call's position among the message's `messages_send` calls. */
  position: number
  /** The input `title` of every `messages_send` call in the message, in order. */
  callTitles: (string | undefined)[]
  /** The message is still streaming: no match yet means "not yet". */
  isLive: boolean
}

function Pending() {
  return (
    <div className={CARD_CLASS} aria-busy="true">
      <Skeleton className="h-4 w-40" />
      <Skeleton className="h-3 w-64" />
    </div>
  )
}

/**
 * The `messages_send` tool event: finds the draft the call made (plan §3.4)
 * and renders its card, or the state of the search. Same in compact and
 * detailed modes — it is a decision, not trace. Nothing from the tool input
 * is rendered; it is used to match only.
 */
export function MessageDraftBlock({
  messageId,
  position,
  callTitles,
  isLive,
}: MessageDraftBlockProps) {
  const { sessionId } = useComponentRefChat()
  const drafts = useMessageDrafts(sessionId ?? undefined, messageId)
  const { data, refetch } = drafts

  const own = messageId ? (data?.data ?? []) : []
  const match = matchDraftsToCalls(own, callTitles)
  const mine = match.byCall[position] ?? null
  // Drafts no call claimed sit after the last call.
  const extras = position === callTitles.length - 1 ? match.leftovers : []
  const settledUnmatched =
    !!data && !!messageId && !isLive && !mine && extras.length === 0

  // A dropped creation event leaves a settled call unmatched; read once more.
  const rechecked = useRef(false)
  useEffect(() => {
    if (!settledUnmatched || rechecked.current) return
    rechecked.current = true
    void refetch()
  }, [settledUnmatched, refetch])

  if (!sessionId) {
    // Not the owner's chat view (a shared or embedded page): nothing to act on.
    return (
      <div
        className={cn(
          CARD_CLASS,
          "flex items-center gap-2 space-y-0 text-xs text-muted-foreground",
        )}
      >
        <Mail className="h-3.5 w-3.5 shrink-0" />A message prepared for the
        chat's owner to approve.
      </div>
    )
  }
  if (drafts.isError && !data) {
    return (
      <div className={CARD_CLASS}>
        <QueryErrorAlert
          compact
          error={drafts.error}
          fallback="Couldn't load this message."
          onRetry={() => void refetch()}
        />
      </div>
    )
  }
  if (!data || !messageId || (isLive && !mine)) return <Pending />

  return (
    <>
      {mine ? (
        <MessageDraftCard item={mine} />
      ) : (
        extras.length === 0 && (
          <div className={CARD_CLASS}>
            <StatusLine
              icon={<XCircle className="h-3.5 w-3.5 text-destructive" />}
            >
              This message wasn't prepared, so nothing was sent.
            </StatusLine>
          </div>
        )
      )}
      {extras.map((draft) => (
        <MessageDraftCard key={draft.id} item={draft} />
      ))}
    </>
  )
}
