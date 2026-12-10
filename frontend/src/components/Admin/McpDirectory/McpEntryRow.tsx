import { useQueryClient } from "@tanstack/react-query"
import { BadgeCheck, Plug } from "lucide-react"
import { useState } from "react"

import type { McpDirectoryEntryPublic } from "@/client"
import {
  isRowBackgroundClick,
  ListRow,
  RowFlag,
  RowInfo,
  type RowStatus,
} from "@/components/Common/ListRow"
import { formatRelativeTimestamp } from "@/components/Common/RelativeTime"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { entryAccessLabel } from "@/utils/marketplace"
import {
  type McpEntryActions,
  McpEntryActionsMenu,
} from "./McpEntryActionsMenu"
import { isRowPending, useRowPending } from "./mcpDirectoryApi"
import {
  authFlag,
  sourceLabel,
  TRANSPORT_COPY,
  TRANSPORT_ICON,
  transportBadgeLabel,
} from "./mcpDirectoryCopy"
import type { McpTransport } from "./mcpEntryDraft"

type Entry = McpDirectoryEntryPublic

/** The row's title button — also where focus lands after a menu write. */
export const entryTitleId = (entryId: string) => `mcp-entry-title-${entryId}`

/** 24 px tile: the server's icon, or `Plug` when it has none or it fails. */
function ServerTile({ iconUrl }: { iconUrl: string | null | undefined }) {
  const [failed, setFailed] = useState(false)
  return (
    <span className="flex h-6 w-6 shrink-0 items-center justify-center overflow-hidden rounded-md border bg-muted/50">
      {iconUrl && !failed ? (
        <img
          src={iconUrl}
          alt=""
          className="h-full w-full object-contain"
          onError={() => setFailed(true)}
        />
      ) : (
        <Plug className="h-3.5 w-3.5 text-muted-foreground" />
      )}
    </span>
  )
}

/**
 * The row's real control: keyboard and screen readers reach the Edit Sheet
 * here, the row click is the enhancement. Inert while a write on the row is
 * in flight, like the row itself.
 */
function EntryTitleButton({
  entry,
  onOpen,
}: {
  entry: Entry
  onOpen: () => void
}) {
  const pending = useRowPending(entry) !== null
  return (
    <button
      type="button"
      id={entryTitleId(entry.id)}
      className="block max-w-full truncate text-left text-sm font-medium hover:underline aria-disabled:cursor-default aria-disabled:no-underline"
      aria-disabled={pending || undefined}
      onClick={() => {
        if (!pending) onOpen()
      }}
    >
      {entry.title}
    </button>
  )
}

function VerifiedMark() {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span className="flex shrink-0">
          <BadgeCheck className="h-3.5 w-3.5 text-primary" />
          <span className="sr-only">Verified publisher</span>
        </span>
      </TooltipTrigger>
      <TooltipContent side="top" className="text-xs">
        Verified publisher
      </TooltipContent>
    </Tooltip>
  )
}

/** Visible / allowed / banned as the leading dot; a ban carries its reason. */
function accessStatus(entry: Entry): RowStatus {
  const { label, tone } = entryAccessLabel(entry.access)
  if (entry.access !== "banned") {
    return { tone, label: label === "Visible" ? "Visible to users" : label }
  }
  const changed = entry.access_changed_at
    ? formatRelativeTimestamp(entry.access_changed_at)
    : null
  const detail = [
    entry.access_reason?.trim() || null,
    changed && `Changed ${changed}`,
  ]
    .filter(Boolean)
    .join(" · ")
  return { tone, label: detail ? `${label} — ${detail}` : label }
}

function TransportFlag({ entry }: { entry: Entry }) {
  const transport = entry.transport as McpTransport
  if (!Object.keys(TRANSPORT_ICON).includes(transport)) return null
  const label =
    transport === "stdio"
      ? `Local process — ${transportBadgeLabel(entry)}`
      : TRANSPORT_COPY[transport].label
  return <RowFlag icon={TRANSPORT_ICON[transport]} label={label} />
}

/**
 * One server in the MCP Directory card: dot · tile · title · flags · `⋯`.
 * The title opens the Edit Sheet; a click on the rest of the row does too,
 * except while a write on the row is in flight.
 */
export function McpEntryRow({
  entry,
  actions,
}: {
  entry: Entry
  actions: McpEntryActions
}) {
  const queryClient = useQueryClient()
  const auth = authFlag(entry.auth)
  const updated = formatRelativeTimestamp(entry.updated_at)

  return (
    // biome-ignore lint/a11y/noStaticElementInteractions: the title button is the row's keyboard control; this click is the pointer enhancement (§2 Rows that open Details).
    // biome-ignore lint/a11y/useKeyWithClickEvents: as above — keyboard users open the same Sheet through the title button.
    <div
      className="cursor-pointer"
      onClick={(event) => {
        if (!isRowBackgroundClick(event)) return
        // A row with a write in flight is not a way into it.
        if (!isRowPending(queryClient, entry.id)) actions.onEdit(entry)
      }}
    >
      <ListRow
        status={accessStatus(entry)}
        muted={entry.access === "banned"}
        icon={<ServerTile iconUrl={entry.icon_url} />}
        title={
          <EntryTitleButton
            entry={entry}
            onOpen={() => actions.onEdit(entry)}
          />
        }
        badges={entry.verified ? <VerifiedMark /> : undefined}
        flags={
          <>
            <TransportFlag entry={entry} />
            {auth && <RowFlag icon={auth.icon} label={auth.label} />}
            <RowInfo
              facts={[
                entry.name,
                entry.publisher_name && `Publisher ${entry.publisher_name}`,
                sourceLabel(entry.source),
                updated && `Updated ${updated}`,
              ]}
            />
          </>
        }
      >
        <McpEntryActionsMenu entry={entry} actions={actions} />
      </ListRow>
    </div>
  )
}
