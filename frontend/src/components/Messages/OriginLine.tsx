import { Link } from "@tanstack/react-router"
import { MessageSquare } from "lucide-react"

import type { UserMessagePublic } from "@/client"
import { PLAIN_SESSION_SEARCH } from "@/utils/sessionLink"

/**
 * S12 — the chat a message came out of, for the one person it belongs to:
 * the sender's own chat that drafted it, or, on a reply, the recipient's own
 * chat their message was sent from. Absent, nothing renders.
 */
export function OriginLine({ message }: { message: UserMessagePublic }) {
  const sessionId =
    message.origin_session_id || message.reply_to_origin_session_id
  if (!sessionId) return null
  const label = message.origin_session_id
    ? "Sent from your chat"
    : "Continue in the chat that sent it"

  return (
    <p className="flex items-center gap-1.5 text-sm text-muted-foreground">
      <MessageSquare className="h-3.5 w-3.5 shrink-0" />
      <Link
        to="/session/$sessionId"
        params={{ sessionId }}
        search={PLAIN_SESSION_SEARCH}
        className="hover:underline"
      >
        {label}
      </Link>
    </p>
  )
}
