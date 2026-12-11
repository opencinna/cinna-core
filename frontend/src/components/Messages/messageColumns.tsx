import { Link } from "@tanstack/react-router"
import type { ColumnDef } from "@tanstack/react-table"
import { Paperclip } from "lucide-react"

import type { UserMessageListItem } from "@/client"
import { RowFlag } from "@/components/Common/ListRow"
import { RelativeTime } from "@/components/Common/RelativeTime"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { cn } from "@/lib/utils"
import { plural } from "@/utils/format"
import { MessageActionsMenu } from "./MessageActionsMenu"
import { isSentBy, isUnread, otherPerson, personName } from "./messageFormat"
import type { MessageBox } from "./messageQueries"

interface MessageColumnsOptions {
  box: MessageBox
  currentUserId: string
  onDelete: (message: UserMessageListItem) => void
}

/** "Bob" in Inbox, "To Bob" in Sent, either direction in Archived. */
function personLabel(
  message: UserMessageListItem,
  { box, currentUserId }: MessageColumnsOptions,
): string {
  const name = personName(otherPerson(message, currentUserId))
  if (box === "inbox") return name
  return isSentBy(message, currentUserId) ? `To ${name}` : `From ${name}`
}

function WaitingDot() {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span className="flex items-center">
          <span className="h-2 w-2 rounded-full bg-primary" />
          <span className="sr-only">Waiting for you</span>
        </span>
      </TooltipTrigger>
      <TooltipContent side="top" className="text-xs">
        Waiting for you
      </TooltipContent>
    </Tooltip>
  )
}

function MessageCell({
  message,
  options,
}: {
  message: UserMessageListItem
  options: MessageColumnsOptions
}) {
  const unread = isUnread(message, options.currentUserId)
  const files = message.files?.length ?? 0

  return (
    <div className="flex min-w-0 gap-2">
      {options.box === "inbox" && (
        // Kept when there is no dot, so every title starts at the same place.
        <span className="flex h-5 w-2 shrink-0 items-center">
          {!message.handled_at && <WaitingDot />}
        </span>
      )}
      <div className="min-w-0 flex-1">
        <div className="flex min-w-0 items-center gap-2">
          <Link
            to="/message/$messageId"
            params={{ messageId: message.id }}
            className={cn(
              "min-w-0 truncate rounded-sm text-sm outline-none hover:underline focus-visible:ring-[3px] focus-visible:ring-ring/50",
              unread ? "font-semibold" : "font-normal",
            )}
          >
            {unread && <span className="sr-only">Unread: </span>}
            {message.title}
          </Link>
          {files > 0 && (
            <span className="shrink-0">
              <RowFlag icon={Paperclip} label={plural(files, "file")} />
            </span>
          )}
        </div>
        <p className="mt-0.5 truncate text-xs text-muted-foreground">
          <span className="lg:hidden">{personLabel(message, options)} · </span>
          {message.summary}
        </p>
      </div>
    </div>
  )
}

function PersonCell({ label }: { label: string }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <p className="truncate text-sm">{label}</p>
      </TooltipTrigger>
      <TooltipContent side="top" className="max-w-sm break-words text-xs">
        {label}
      </TooltipContent>
    </Tooltip>
  )
}

export function getMessageColumns(
  options: MessageColumnsOptions,
): ColumnDef<UserMessageListItem>[] {
  return [
    {
      id: "person",
      header: "Person",
      meta: { className: "hidden w-[200px] lg:table-cell" },
      cell: ({ row }) => (
        <PersonCell label={personLabel(row.original, options)} />
      ),
    },
    {
      id: "message",
      header: "Message",
      cell: ({ row }) => (
        <MessageCell message={row.original} options={options} />
      ),
    },
    {
      id: "date",
      header: "Date",
      meta: {
        className:
          "w-[110px] whitespace-normal lg:w-[160px] lg:whitespace-nowrap",
      },
      cell: ({ row }) => (
        <RelativeTime
          timestamp={row.original.created_at}
          showTooltip
          className="text-xs text-muted-foreground"
        />
      ),
    },
    {
      id: "actions",
      header: "Actions",
      meta: { className: "w-12 px-2 text-right" },
      cell: ({ row }) => (
        <div className="flex justify-end">
          <MessageActionsMenu
            message={row.original}
            currentUserId={options.currentUserId}
            onDelete={() => options.onDelete(row.original)}
          />
        </div>
      ),
    },
  ]
}
