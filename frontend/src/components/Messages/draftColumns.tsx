import type { ColumnDef } from "@tanstack/react-table"
import { Clock, Paperclip, UserSearch } from "lucide-react"

import type { UserMessageDraftListItem } from "@/client"
import { RowFlag } from "@/components/Common/ListRow"
import {
  formatRelativeTimestamp,
  RelativeTime,
} from "@/components/Common/RelativeTime"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { plural } from "@/utils/format"
import { DraftRowMenu } from "./DraftRowMenu"
import { draftTitle, recipientName } from "./MessageDraftContent"
import { expiresSoon, needsRecipient } from "./messageDraftQueries"

interface DraftColumnsOptions {
  onOpen: (draft: UserMessageDraftListItem) => void
}

function sourceLabel(draft: UserMessageDraftListItem) {
  return draft.source_label || "an agent"
}

function DraftCell({
  draft,
  onOpen,
}: {
  draft: UserMessageDraftListItem
  onOpen: () => void
}) {
  const files = draft.files?.length ?? 0
  const unresolved = needsRecipient(draft)
  const soon = expiresSoon(draft.expires_at)
  const line = unresolved
    ? draft.summary
    : `To ${draft.recipient ? recipientName(draft.recipient) : draft.to} · ${draft.summary}`

  return (
    <div className="min-w-0">
      <div className="flex min-w-0 items-center gap-2">
        <button
          type="button"
          onClick={onOpen}
          className="min-w-0 truncate rounded-sm text-left text-sm font-medium outline-none hover:underline focus-visible:ring-[3px] focus-visible:ring-ring/50"
        >
          {draftTitle(draft)}
        </button>
        {(unresolved || files > 0 || soon) && (
          <span className="flex shrink-0 items-center gap-1.5">
            {unresolved && (
              <RowFlag
                icon={UserSearch}
                tone="warning"
                label="Choose who receives it"
              />
            )}
            {files > 0 && (
              <RowFlag icon={Paperclip} label={plural(files, "file")} />
            )}
            {soon && (
              <RowFlag
                icon={Clock}
                tone="warning"
                label={`Expires ${formatRelativeTimestamp(draft.expires_at) ?? "soon"}`}
              />
            )}
          </span>
        )}
      </div>
      <p className="mt-0.5 truncate text-xs text-muted-foreground">
        <span className="md:hidden">{sourceLabel(draft)} · </span>
        {line}
      </p>
    </div>
  )
}

export function getDraftColumns({
  onOpen,
}: DraftColumnsOptions): ColumnDef<UserMessageDraftListItem>[] {
  return [
    {
      id: "source",
      header: "Source",
      meta: { className: "hidden w-[200px] md:table-cell" },
      cell: ({ row }) => (
        <Tooltip>
          <TooltipTrigger asChild>
            <p className="truncate text-sm">{sourceLabel(row.original)}</p>
          </TooltipTrigger>
          <TooltipContent side="top" className="max-w-sm break-words text-xs">
            {sourceLabel(row.original)}
          </TooltipContent>
        </Tooltip>
      ),
    },
    {
      id: "message",
      header: "Message",
      cell: ({ row }) => (
        <DraftCell draft={row.original} onOpen={() => onOpen(row.original)} />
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
          <DraftRowMenu draft={row.original} />
        </div>
      ),
    },
  ]
}
