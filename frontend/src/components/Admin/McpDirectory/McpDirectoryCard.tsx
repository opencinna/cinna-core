import {
  Ban,
  Globe,
  Import,
  ListFilter,
  Plug,
  Plus,
  Terminal,
} from "lucide-react"
import { type RefObject, useMemo, useRef, useState } from "react"
import type { McpDirectoryEntryPublic } from "@/client"
import { BanEntryDialog } from "@/components/Admin/Addons/BanEntryDialog"
import { AddMcpServerDialog } from "@/components/Admin/McpDirectory/AddMcpServerDialog"
import { DeleteMcpServerDialog } from "@/components/Admin/McpDirectory/DeleteMcpServerDialog"
import { EditMcpServerSheet } from "@/components/Admin/McpDirectory/EditMcpServerSheet"
import { ImportMcpDirectoryDialog } from "@/components/Admin/McpDirectory/ImportMcpDirectoryDialog"
import type { McpEntryActions } from "@/components/Admin/McpDirectory/McpEntryActionsMenu"
import {
  entryTitleId,
  McpEntryRow,
} from "@/components/Admin/McpDirectory/McpEntryRow"
import {
  useMcpDirectoryEntries,
  useSetEntryAccess,
} from "@/components/Admin/McpDirectory/mcpDirectoryApi"
import { CompactPager, useCompactPage } from "@/components/Common/CompactPager"
import { FilterMenu, type FilterOption } from "@/components/Common/FilterMenu"
import { ListRowGroup } from "@/components/Common/ListRow"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import {
  TableEmptyBlock,
  TableSearchInput,
} from "@/components/Common/TableSearchInput"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Skeleton } from "@/components/ui/skeleton"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { useDialogSession } from "@/hooks/useDialogSession"

type Entry = McpDirectoryEntryPublic
type ServerFilter = "all" | "remote" | "local" | "banned"

const FILTERS: readonly FilterOption<ServerFilter>[] = [
  { value: "all", label: "All servers", icon: ListFilter },
  { value: "remote", label: "Remote", icon: Globe },
  { value: "local", label: "Local process", icon: Terminal },
  { value: "banned", label: "Banned", icon: Ban },
]

const BAN_EFFECT =
  "Users can no longer find or add it. Agents that already use it keep their copy."

function matchesFilter(entry: Entry, filter: ServerFilter): boolean {
  if (filter === "remote") return entry.transport !== "stdio"
  if (filter === "local") return entry.transport === "stdio"
  if (filter === "banned") return entry.access === "banned"
  return true
}

function matchesQuery(entry: Entry, query: string): boolean {
  return [entry.name, entry.title, entry.publisher_name]
    .filter(Boolean)
    .some((field) => (field as string).toLowerCase().includes(query))
}

function PendingRows() {
  return (
    <div className="space-y-2">
      {Array.from({ length: 5 }).map((_, index) => (
        <Skeleton key={index} className="h-10 w-full rounded-md" />
      ))}
    </div>
  )
}

function McpDirectoryList({
  addButtonRef,
}: {
  /** Focus target when a delete leaves no list to return to. */
  addButtonRef: RefObject<HTMLButtonElement | null>
}) {
  const entries = useMcpDirectoryEntries()
  const setAccess = useSetEntryAccess()
  const [search, setSearch] = useState("")
  const searchRef = useRef<HTMLInputElement>(null)
  const [filter, setFilter] = useState<ServerFilter>("all")
  const [editTarget, setEditTarget] = useState<Entry | null>(null)
  const [banTarget, setBanTarget] = useState<Entry | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<Entry | null>(null)

  const clearSearch = () => {
    setSearch("")
    searchRef.current?.focus()
  }
  const clearFilters = () => {
    setFilter("all")
    clearSearch()
  }

  const actions = useMemo<McpEntryActions>(
    () => ({
      onEdit: setEditTarget,
      onBan: setBanTarget,
      onDelete: setDeleteTarget,
      onUnban: (entry) => {
        setAccess.mutate({ entry, access: "default" })
        // The menu trigger becomes the pending spinner; focus goes to the
        // row's title once the menu has handed it back to the trigger.
        setTimeout(
          () => document.getElementById(entryTitleId(entry.id))?.focus(),
          0,
        )
      },
    }),
    [setAccess.mutate],
  )

  const query = search.trim().toLowerCase()
  const rows = useMemo(
    () =>
      (entries.data?.data ?? []).filter(
        (entry) =>
          matchesFilter(entry, filter) &&
          (!query || matchesQuery(entry, query)),
      ),
    [entries.data, filter, query],
  )
  // A new filter or search starts at page 1; a refetch keeps the page.
  const { pageItems, pager } = useCompactPage(rows, `${filter}|${query}`)

  if (entries.isError && entries.data === undefined) {
    return (
      <QueryErrorAlert
        error={entries.error}
        fallback="Couldn't load the MCP directory"
        onRetry={() => entries.refetch()}
      />
    )
  }

  if (entries.data === undefined) return <PendingRows />

  if (entries.data.data.length === 0) {
    // One sentence, no buttons: the card header carries Add and Import.
    return (
      <p className="py-8 text-center text-sm text-muted-foreground">
        No MCP servers in the directory yet — add one or import from opencinna.
      </p>
    )
  }

  // Any entry still in the list — the targets are re-read so a refetch that
  // changes a row reaches its open dialog.
  const latest = (target: Entry | null) =>
    target
      ? (entries.data?.data.find((e) => e.id === target.id) ?? target)
      : null
  const banEntry = latest(banTarget)
  const deleteEntry = latest(deleteTarget)

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <TableSearchInput
          ref={searchRef}
          value={search}
          onChange={setSearch}
          onClear={clearSearch}
          placeholder="Search servers"
          ariaLabel="Search servers by name, title or publisher"
        />
        <FilterMenu
          options={FILTERS}
          value={filter}
          onChange={setFilter}
          allValue="all"
        />
      </div>

      {rows.length === 0 ? (
        <TableEmptyBlock text="No servers match.">
          <Button variant="link" size="sm" onClick={clearFilters}>
            Clear filters
          </Button>
        </TableEmptyBlock>
      ) : (
        <div>
          <ListRowGroup>
            {pageItems.map((entry) => (
              <McpEntryRow key={entry.id} entry={entry} actions={actions} />
            ))}
          </ListRowGroup>
          <CompactPager {...pager} noun="servers" />
        </div>
      )}

      {editTarget && (
        <EditMcpServerSheet
          key={editTarget.id}
          entry={editTarget}
          onClose={() => setEditTarget(null)}
        />
      )}

      {banEntry && (
        <BanEntryDialog
          open
          onOpenChange={(open) => {
            if (!open) setBanTarget(null)
          }}
          entryLabel={banEntry.title}
          effectSentence={BAN_EFFECT}
          confirmLabel="Ban server"
          returnFocusId={entryTitleId(banEntry.id)}
          onConfirm={(reason) =>
            setAccess.mutateAsync({ entry: banEntry, access: "banned", reason })
          }
        />
      )}

      {deleteEntry && (
        <DeleteMcpServerDialog
          entry={deleteEntry}
          onClose={() => setDeleteTarget(null)}
          onReturnFocus={(deleted) => {
            const title = deleted
              ? null
              : document.getElementById(entryTitleId(deleteEntry.id))
            // Deleting the only entry swaps the list for the empty message,
            // which takes the search box with it.
            const wasLast =
              deleted &&
              entries.data?.data.every((e) => e.id === deleteEntry.id)
            const fallback = wasLast ? null : searchRef.current
            ;(title ?? fallback ?? addButtonRef.current)?.focus()
          }}
        />
      )}
    </div>
  )
}

/**
 * The servers users can add to their agents: search, filter, edit sheet,
 * ban/unban and delete in the content; Import and Add in the header, each
 * dialog mounted fresh per open.
 */
export function McpDirectoryCard() {
  const add = useDialogSession()
  const importer = useDialogSession()
  const addButtonRef = useRef<HTMLButtonElement>(null)

  return (
    <Card>
      <CardHeader className="pb-3">
        <div className="flex items-center justify-between gap-2">
          <CardTitle className="flex items-center gap-2 min-w-0">
            <Plug className="h-5 w-5" />
            MCP Directory
          </CardTitle>
          {/* Half-width header (§2 Card header): the secondary action is an
              icon button, the primary reads "Add" with the full phrase as
              its accessible name — the title already names the noun. */}
          <div className="flex shrink-0 items-center gap-2">
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  variant="outline"
                  size="icon"
                  className="h-8 w-8"
                  aria-label="Import from opencinna"
                  onClick={importer.show}
                >
                  <Import className="h-4 w-4" />
                </Button>
              </TooltipTrigger>
              <TooltipContent side="top" className="text-xs">
                Import from opencinna
              </TooltipContent>
            </Tooltip>
            <Button
              ref={addButtonRef}
              size="sm"
              aria-label="Add MCP server"
              onClick={add.show}
            >
              <Plus className="mr-1 h-4 w-4" />
              Add
            </Button>
          </div>
        </div>
        <CardDescription>
          Servers users can add to their agents.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <McpDirectoryList addButtonRef={addButtonRef} />
      </CardContent>
      <AddMcpServerDialog
        key={`add-${add.key}`}
        open={add.open}
        onOpenChange={add.setOpen}
      />
      <ImportMcpDirectoryDialog
        key={`import-${importer.key}`}
        open={importer.open}
        onOpenChange={importer.setOpen}
      />
    </Card>
  )
}
