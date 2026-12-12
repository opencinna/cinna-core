import {
  Archive,
  ArchiveRestore,
  Bell,
  BellOff,
  ListTodo,
  Loader2,
  Trash2,
} from "lucide-react"

import type { UserMessageListItem } from "@/client"
import { RowActionsMenu } from "@/components/Common/RowActionsMenu"
import {
  DropdownMenuItem,
  DropdownMenuSeparator,
} from "@/components/ui/dropdown-menu"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { isSentBy, otherPerson, personName } from "./messageFormat"
import { useMutedPeople } from "./messageQueries"
import {
  type MessageAction,
  useMessageAction,
  usePendingMessageAction,
} from "./useMessageAction"

const PENDING: Partial<Record<MessageAction, string>> = {
  archive: "Archiving…",
  unarchive: "Unarchiving…",
  mute: "Muting…",
  unmute: "Unmuting…",
  delete: "Deleting…",
}

interface MessageActionsMenuProps {
  message: UserMessageListItem
  currentUserId: string
  onDelete: () => void
  /** After an archive lands (the page goes back to the list). */
  onArchived?: () => void
  /** On the message page of a received message only (S11). */
  onMakeTask?: () => void
}

/** The `⋯` of a message, in the list and on its page. */
export function MessageActionsMenu({
  message,
  currentUserId,
  onDelete,
  onArchived,
  onMakeTask,
}: MessageActionsMenuProps) {
  const person = otherPerson(message, currentUserId)
  const mutable = person !== null && !isSentBy(message, currentUserId)
  const mutes = useMutedPeople(mutable)
  const pending = usePendingMessageAction(message.id)
  const action = useMessageAction(message.id, person)

  const pendingLabel = pending && PENDING[pending]
  if (pendingLabel) {
    return (
      <Tooltip>
        <TooltipTrigger asChild>
          <span
            className="flex h-7 w-7 items-center justify-center"
            aria-live="polite"
          >
            <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" />
            <span className="sr-only">{pendingLabel}</span>
          </span>
        </TooltipTrigger>
        <TooltipContent side="top" className="text-xs">
          {pendingLabel}
        </TooltipContent>
      </Tooltip>
    )
  }

  const muted = mutes.data?.data.some((mute) => mute.user.id === person?.id)
  const name = personName(person)

  return (
    <RowActionsMenu label={`the message ${message.title}`}>
      {onMakeTask && (
        <DropdownMenuItem onSelect={onMakeTask}>
          <ListTodo />
          Make a task…
        </DropdownMenuItem>
      )}
      {message.archived ? (
        <DropdownMenuItem onSelect={() => action.mutate("unarchive")}>
          <ArchiveRestore />
          Unarchive
        </DropdownMenuItem>
      ) : (
        <DropdownMenuItem
          // On the call, not the hook: it must not run once the user has left.
          onSelect={() => action.mutate("archive", { onSuccess: onArchived })}
        >
          <Archive />
          Archive
        </DropdownMenuItem>
      )}
      {mutable &&
        muted !== undefined &&
        (muted ? (
          <DropdownMenuItem
            className="max-w-64"
            onSelect={() => action.mutate("unmute")}
          >
            <Bell />
            <span className="min-w-0 break-words">Unmute {name}</span>
          </DropdownMenuItem>
        ) : (
          <DropdownMenuItem
            className="w-64 items-start"
            onSelect={() => action.mutate("mute")}
          >
            <BellOff className="mt-0.5" />
            <span className="min-w-0 break-words">
              Mute {name}
              <span className="block text-xs text-muted-foreground">
                Future messages go to Archived. They aren't told.
              </span>
            </span>
          </DropdownMenuItem>
        ))}
      <DropdownMenuSeparator />
      <DropdownMenuItem variant="destructive" onSelect={onDelete}>
        <Trash2 />
        Delete…
      </DropdownMenuItem>
    </RowActionsMenu>
  )
}
