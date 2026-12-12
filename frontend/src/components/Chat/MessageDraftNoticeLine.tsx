import { Link } from "@tanstack/react-router"
import {
  CheckCircle2,
  CircleSlash,
  type LucideIcon,
  TimerOff,
} from "lucide-react"

import type { MessageDraftSystemNotice } from "@/utils/messageDrafts"
import { NoticeLine, withoutCinnaPrefix } from "./NoticeLine"

const NOTICE: Record<
  string,
  { icon: LucideIcon; tone: string; sentence: (title: string) => string }
> = {
  sent: {
    icon: CheckCircle2,
    tone: "text-success",
    sentence: (t) => `Told the agent: you sent “${t}”`,
  },
  declined: {
    icon: CircleSlash,
    tone: "text-muted-foreground",
    sentence: (t) => `Told the agent: you declined “${t}”`,
  },
  expired: {
    icon: TimerOff,
    tone: "text-muted-foreground",
    sentence: (t) => `Told the agent: “${t}” expired without being sent`,
  },
}

/** S9 — the continuation the platform sent the agent after a draft was decided. */
export function MessageDraftNoticeLine({
  notice,
  content,
}: {
  notice: MessageDraftSystemNotice
  content: string
}) {
  const known = notice.state ? NOTICE[notice.state] : undefined
  if (!known) return <NoticeLine sentence={withoutCinnaPrefix(content)} />

  const messageId = notice.state === "sent" ? notice.message_id : null
  return (
    <NoticeLine
      icon={known.icon}
      tone={known.tone}
      sentence={known.sentence(notice.title || "the message")}
      link={
        messageId && (
          <Link
            to="/message/$messageId"
            params={{ messageId }}
            className="hover:underline"
          >
            Open message
          </Link>
        )
      }
      content={content || undefined}
    />
  )
}
