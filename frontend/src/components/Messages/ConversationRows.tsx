import { Link } from "@tanstack/react-router"
import { useRef, useState } from "react"

import type { UserMessagePublic } from "@/client"
import { ListRow, ListRowGroup } from "@/components/Common/ListRow"
import { RelativeTime } from "@/components/Common/RelativeTime"
import { Button } from "@/components/ui/button"
import { cn } from "@/lib/utils"
import { isSentBy, isUnread, personName } from "./messageFormat"

const PREVIEW = 5

function ConversationRow({
  message,
  currentUserId,
}: {
  message: UserMessagePublic
  currentUserId: string
}) {
  const unread = isUnread(message, currentUserId)
  const author = isSentBy(message, currentUserId)
    ? "You"
    : personName(message.sender ?? null)

  return (
    <Link
      to="/message/$messageId"
      params={{ messageId: message.id }}
      className="block outline-none focus-visible:bg-muted/40 focus-visible:ring-[3px] focus-visible:ring-inset focus-visible:ring-ring/50"
    >
      <ListRow
        title={
          <>
            {unread && <span className="sr-only">Unread: </span>}
            <span
              title={author}
              className={cn(unread ? "font-semibold" : "font-normal")}
            >
              {author}
            </span>
            <span
              className={cn(
                "ml-2",
                unread ? "font-semibold" : "font-normal text-muted-foreground",
              )}
            >
              {message.summary}
            </span>
          </>
        }
        flags={
          <RelativeTime
            timestamp={message.created_at}
            className="text-xs text-muted-foreground"
          />
        }
      />
    </Link>
  )
}

interface ConversationRowsProps {
  side: "earlier" | "later"
  /** Oldest first. */
  messages: UserMessagePublic[]
  currentUserId: string
}

/** The messages of the conversation before, or after, the open one. */
export function ConversationRows({
  side,
  messages,
  currentUserId,
}: ConversationRowsProps) {
  const [showAll, setShowAll] = useState(false)
  const ref = useRef<HTMLElement>(null)
  if (messages.length === 0) return null

  const earlier = side === "earlier"
  const nearest = earlier
    ? messages.slice(-PREVIEW)
    : messages.slice(0, PREVIEW)
  const shown = showAll ? messages : nearest
  const hidden = messages.length - shown.length
  const more = hidden > 0 && (
    <Button
      variant="link"
      size="sm"
      className="h-auto p-0"
      onClick={() => {
        setShowAll(true)
        // The button goes, so focus moves to the list it opened.
        ref.current?.focus()
      }}
    >
      Show {hidden} {side}
    </Button>
  )

  return (
    <section ref={ref} tabIndex={-1} className="space-y-2 outline-none">
      <h2 className="text-xs text-muted-foreground">
        {earlier ? "Earlier" : "Later"} in this conversation
      </h2>
      {earlier && more}
      <ListRowGroup>
        {shown.map((message) => (
          <ConversationRow
            key={message.id}
            message={message}
            currentUserId={currentUserId}
          />
        ))}
      </ListRowGroup>
      {!earlier && more}
    </section>
  )
}
