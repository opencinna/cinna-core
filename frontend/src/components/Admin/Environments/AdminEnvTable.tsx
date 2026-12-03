import {
  createColumnHelper,
  flexRender,
  getCoreRowModel,
  getPaginationRowModel,
  type OnChangeFn,
  type PaginationState,
  type RowSelectionState,
  useReactTable,
} from "@tanstack/react-table"
import { Link } from "@tanstack/react-router"
import { History } from "lucide-react"
import { useEffect, useState } from "react"
import type { AdminAgentEnvironmentPublic } from "@/client"
import { DataTablePagination } from "@/components/Common/DataTablePagination"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { AdminEnvBulkRebuildDialog } from "./AdminEnvBulkRebuildDialog"
import {
  BundleCell,
  DateCell,
  ImageTagCell,
  InUseBadge,
  ModelHealthCell,
  StaleBadge,
  StatusBadge,
  TRANSITIONAL_STATUSES,
  VersionCell,
} from "./AdminEnvCells"

export { TRANSITIONAL_STATUSES }

// ---------------------------------------------------------------------------
// Column definitions
// ---------------------------------------------------------------------------

const columnHelper = createColumnHelper<AdminAgentEnvironmentPublic>()

/** This environment's operations, on the Logs tab. */
function EnvLogsLink({ env }: { env: AdminAgentEnvironmentPublic }) {
  const name = [env.agent_name, env.instance_name].filter(Boolean).join(" · ")
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button variant="ghost" size="icon" className="h-7 w-7" asChild>
          <Link
            to="/admin/agent-envs"
            search={{ env: env.id }}
            hash="logs"
            aria-label={`View logs for ${name}`}
          >
            <History className="h-3.5 w-3.5" />
          </Link>
        </Button>
      </TooltipTrigger>
      <TooltipContent side="top" className="text-xs">
        View this environment&apos;s logs
      </TooltipContent>
    </Tooltip>
  )
}

const columns = [
  columnHelper.display({
    id: "select",
    header: ({ table }) => (
      <Checkbox
        checked={
          table.getIsAllPageRowsSelected() ||
          (table.getIsSomePageRowsSelected() && "indeterminate")
        }
        onCheckedChange={(v) => table.toggleAllPageRowsSelected(!!v)}
        aria-label="Select all on this page"
      />
    ),
    cell: ({ row }) => {
      const isTransitional = TRANSITIONAL_STATUSES.has(row.original.status)
      return (
        <Checkbox
          checked={row.getIsSelected()}
          onCheckedChange={(v) => row.toggleSelected(!!v)}
          disabled={isTransitional}
          aria-label="Select row"
        />
      )
    },
    size: 40,
    enableSorting: false,
  }),
  columnHelper.accessor("agent_name", {
    header: "Agent",
    cell: ({ row }) => (
      <div>
        <p className="text-sm font-medium truncate max-w-[160px]">
          {row.original.agent_name}
        </p>
        <p className="text-xs text-muted-foreground truncate max-w-[160px]">
          {row.original.owner_email}
        </p>
      </div>
    ),
  }),
  // Right after Agent, not last: the table scrolls sideways and a last column
  // is off-screen at 1024.
  columnHelper.display({
    id: "logs",
    header: () => <span className="sr-only">Logs</span>,
    cell: ({ row }) => <EnvLogsLink env={row.original} />,
    size: 40,
  }),
  columnHelper.accessor("env_name", {
    header: "Template",
    cell: (info) => (
      <Badge variant="outline" className="text-xs font-mono">
        {info.getValue()}
      </Badge>
    ),
  }),
  columnHelper.accessor("status", {
    header: "Status",
    cell: (info) => <StatusBadge status={info.getValue()} />,
  }),
  columnHelper.accessor("is_stale", {
    header: "Stale",
    cell: ({ row }) => (
      <StaleBadge
        isStale={row.original.is_stale}
        currentTag={row.original.current_image_tag ?? null}
        expectedTag={row.original.expected_image_tag ?? null}
      />
    ),
  }),
  // The image axis reads as one group and sits in the first viewport: Stale,
  // then what the row really runs (image, OpenCode, Claude Code) against
  // what its template expects.
  columnHelper.accessor("image_version", {
    header: "Image",
    cell: ({ row }) => (
      <VersionCell
        live={row.original.image_version}
        expected={row.original.expected_image_version}
        readAt={row.original.runtime_manifest_at}
        source={row.original.runtime_manifest_source}
      />
    ),
  }),
  columnHelper.accessor("opencode_version", {
    header: "OpenCode",
    cell: ({ row }) => (
      <VersionCell
        live={row.original.opencode_version}
        expected={row.original.expected_opencode_version}
        readAt={row.original.runtime_manifest_at}
        source={row.original.runtime_manifest_source}
      />
    ),
  }),
  columnHelper.accessor("claude_code_version", {
    header: "Claude Code",
    cell: ({ row }) => {
      const sdk = row.original.claude_agent_sdk_version || null
      return (
        <VersionCell
          live={row.original.claude_code_version}
          expected={row.original.expected_claude_code_version}
          readAt={row.original.runtime_manifest_at}
          source={row.original.runtime_manifest_source}
          extra={sdk ? `SDK ${sdk}` : null}
        />
      )
    },
  }),
  columnHelper.accessor("in_use", {
    header: "In use",
    cell: ({ row }) => (
      <InUseBadge
        inUse={row.original.in_use}
        count={row.original.active_sessions_count}
      />
    ),
  }),
  columnHelper.accessor("bundle_id", {
    header: "Bundle",
    cell: ({ row }) => <BundleCell env={row.original} />,
  }),
  columnHelper.accessor("instance_name", {
    header: "Instance",
    cell: (info) => (
      <span className="text-sm truncate max-w-[120px] block">
        {info.getValue()}
      </span>
    ),
  }),
  columnHelper.accessor("model_health_warning", {
    header: "Model",
    cell: ({ row }) => (
      <ModelHealthCell warning={row.original.model_health_warning ?? false} />
    ),
  }),
  columnHelper.accessor("current_image_tag", {
    header: "Current tag",
    cell: (info) => <ImageTagCell tag={info.getValue() ?? null} />,
  }),
  columnHelper.accessor("last_build_at", {
    header: "Last built",
    cell: (info) => <DateCell date={info.getValue() ?? null} />,
  }),
  columnHelper.accessor("last_activity_at", {
    header: "Last activity",
    cell: (info) => <DateCell date={info.getValue() ?? null} />,
  }),
]

// ---------------------------------------------------------------------------
// Table component
// ---------------------------------------------------------------------------

interface AdminEnvTableProps {
  data: AdminAgentEnvironmentPublic[]
  onRebuildSelected: (ids: string[]) => Promise<void>
  isRebuildPending: boolean
  rowSelection: RowSelectionState
  onRowSelectionChange: OnChangeFn<RowSelectionState>
  pagination: PaginationState
  onPaginationChange: OnChangeFn<PaginationState>
  /**
   * Resets every filter. Passed only while a filter is active: version facets
   * make an empty combination likely, and the empty row then says so and
   * offers the way back.
   */
  onClearFilters?: () => void
}

export function AdminEnvTable({
  data,
  onRebuildSelected,
  isRebuildPending,
  rowSelection,
  onRowSelectionChange,
  pagination,
  onPaginationChange,
  onClearFilters,
}: AdminEnvTableProps) {
  const [confirmOpen, setConfirmOpen] = useState(false)

  const table = useReactTable({
    data,
    columns,
    getCoreRowModel: getCoreRowModel(),
    getPaginationRowModel: getPaginationRowModel(),
    state: { rowSelection, pagination },
    onRowSelectionChange,
    onPaginationChange,
    // The list refetches every minute and on every status event while a
    // rebuild runs; the default reset on new data would throw the admin back
    // to page 1 each time. Filter changes reset the page in the route instead.
    autoResetPageIndex: false,
    enableRowSelection: (row) =>
      !TRANSITIONAL_STATUSES.has(row.original.status),
    getRowId: (row) => row.id,
  })

  // A refetch can shrink the list under the current page (an environment
  // leaves the "in use" filter); land on the last page that still exists
  // rather than an empty one.
  const pageCount = table.getPageCount()
  useEffect(() => {
    if (pagination.pageIndex > 0 && pagination.pageIndex >= pageCount) {
      onPaginationChange((p) => ({
        ...p,
        pageIndex: Math.max(0, pageCount - 1),
      }))
    }
  }, [pageCount, pagination.pageIndex, onPaginationChange])

  // Selection spans pages: the selected row model reads every loaded row, so
  // "Select all stale" and rows ticked on other pages all reach the rebuild.
  const selectedRows = table.getSelectedRowModel().rows.map((r) => r.original)

  const handleRebuildConfirm = async () => {
    await onRebuildSelected(selectedRows.map((r) => r.id))
    setConfirmOpen(false)
  }

  return (
    <div className="space-y-2">
      {/* Bulk actions bar */}
      {selectedRows.length > 0 && (
        <div className="flex items-center gap-3 rounded-md border bg-muted/50 px-4 py-2 text-sm">
          <span className="text-muted-foreground">
            {selectedRows.length} env{selectedRows.length !== 1 ? "s" : ""}{" "}
            selected
          </span>
          <Button
            size="sm"
            onClick={() => setConfirmOpen(true)}
            disabled={isRebuildPending}
          >
            Rebuild Selected
          </Button>
          <Button
            size="sm"
            variant="ghost"
            onClick={() => onRowSelectionChange({})}
          >
            Clear
          </Button>
        </div>
      )}

      {/* Table */}
      <div className="rounded-md border overflow-x-auto">
        <Table>
          <TableHeader className="sticky top-0 bg-background z-10">
            {table.getHeaderGroups().map((hg) => (
              <TableRow key={hg.id}>
                {hg.headers.map((header) => (
                  <TableHead
                    key={header.id}
                    className="whitespace-nowrap text-xs"
                  >
                    {header.isPlaceholder
                      ? null
                      : flexRender(
                          header.column.columnDef.header,
                          header.getContext(),
                        )}
                  </TableHead>
                ))}
              </TableRow>
            ))}
          </TableHeader>
          <TableBody>
            {table.getRowModel().rows.length === 0 ? (
              <TableRow>
                <TableCell
                  colSpan={columns.length}
                  className="h-32 text-center text-muted-foreground text-sm"
                >
                  {onClearFilters ? (
                    <>
                      No environments match these filters.{" "}
                      <Button
                        variant="link"
                        size="sm"
                        className="h-auto px-0"
                        onClick={onClearFilters}
                      >
                        Clear filters
                      </Button>
                    </>
                  ) : (
                    "No environments found."
                  )}
                </TableCell>
              </TableRow>
            ) : (
              table.getRowModel().rows.map((row) => {
                const isTransitional = TRANSITIONAL_STATUSES.has(
                  row.original.status,
                )
                return (
                  <TableRow
                    key={row.id}
                    data-state={row.getIsSelected() ? "selected" : undefined}
                    className={isTransitional ? "opacity-60" : undefined}
                  >
                    {row.getVisibleCells().map((cell) => (
                      <TableCell key={cell.id} className="py-2">
                        {flexRender(
                          cell.column.columnDef.cell,
                          cell.getContext(),
                        )}
                      </TableCell>
                    ))}
                  </TableRow>
                )
              })
            )}
          </TableBody>
        </Table>
      </div>

      <DataTablePagination table={table} itemLabel="environments" />

      {/* Bulk rebuild confirm dialog */}
      <AdminEnvBulkRebuildDialog
        open={confirmOpen}
        onOpenChange={setConfirmOpen}
        selectedEnvs={selectedRows}
        onConfirm={handleRebuildConfirm}
        isPending={isRebuildPending}
      />
    </div>
  )
}

// Export selectAllStale helper so the route can call it
export type { AdminEnvTableProps }
