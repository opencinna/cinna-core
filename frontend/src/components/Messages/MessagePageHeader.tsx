import { Bot, Check, Loader2, Reply } from "lucide-react"
import { useRef } from "react"

import type { UserMessagePublic } from "@/client"
import { RelativeTime } from "@/components/Common/RelativeTime"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { MessageActionsMenu } from "./MessageActionsMenu"
import { isSentBy, otherPerson, personName } from "./messageFormat"
import { useMessageAction } from "./useMessageAction"

interface MessagePageHeaderProps {
  message: UserMessagePublic
  currentUserId: string
  onReply: () => void
  onDelete: () => void
  onArchived: () => void
  onOpenWithAgent: () => void
  onMakeTask: () => void
}

export function MessagePageHeader({
  message,
  currentUserId,
  onReply,
  onDelete,
  onArchived,
  onOpenWithAgent,
  onMakeTask,
}: MessagePageHeaderProps) {
  const headingRef = useRef<HTMLHeadingElement>(null)
  const sent = isSentBy(message, currentUserId)
  const person = otherPerson(message, currentUserId)
  const name = `${sent ? "To" : "From"} ${personName(person)}`
  const done = useMessageAction(message.id, person, {
    // The button goes, so focus moves to the message it was about.
    onSuccess: () => headingRef.current?.focus(),
  })
  const canMarkDone = !sent && !message.archived && !message.handled_at

  return (
    <>
      <div className="min-w-0">
        <div className="flex min-w-0 items-center gap-2">
          <h1
            ref={headingRef}
            tabIndex={-1}
            title={message.title}
            className="truncate text-lg font-semibold outline-none"
          >
            {message.title}
          </h1>
          {message.archived && <Badge variant="outline">Archived</Badge>}
        </div>
        <p className="flex min-w-0 items-center gap-1 text-xs text-muted-foreground">
          {person ? (
            <Tooltip>
              <TooltipTrigger asChild>
                <span className="truncate">{name}</span>
              </TooltipTrigger>
              <TooltipContent className="max-w-sm break-words text-xs">
                {person.email}
              </TooltipContent>
            </Tooltip>
          ) : (
            <span className="truncate">{name}</span>
          )}
          <span aria-hidden="true">·</span>
          <RelativeTime
            timestamp={message.created_at}
            showTooltip
            className="shrink-0 whitespace-nowrap"
          />
        </p>
      </div>
      <div className="flex shrink-0 items-center gap-2">
        {person && (
          <Button size="sm" onClick={onReply}>
            <Reply />
            Reply
          </Button>
        )}
        {/* Received only, also from a deleted sender: the content is the user's. */}
        {!sent && (
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                variant="outline"
                size="sm"
                aria-label="Open with agent"
                onClick={onOpenWithAgent}
              >
                <Bot />
                <span className="hidden lg:inline">Open with agent</span>
              </Button>
            </TooltipTrigger>
            <TooltipContent className="text-xs lg:hidden">
              Open with agent
            </TooltipContent>
          </Tooltip>
        )}
        {canMarkDone && (
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                variant="outline"
                size="sm"
                disabled={done.isPending}
                aria-label="Mark as done"
                onClick={() => done.mutate("handled")}
              >
                {done.isPending ? (
                  <Loader2 className="animate-spin" />
                ) : (
                  <Check />
                )}
                <span className="hidden md:inline">Mark as done</span>
              </Button>
            </TooltipTrigger>
            <TooltipContent className="text-xs md:hidden">
              Mark as done
            </TooltipContent>
          </Tooltip>
        )}
        <MessageActionsMenu
          message={message}
          currentUserId={currentUserId}
          onDelete={onDelete}
          onArchived={onArchived}
          onMakeTask={sent ? undefined : onMakeTask}
        />
      </div>
    </>
  )
}
