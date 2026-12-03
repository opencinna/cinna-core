import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query"
import { useNavigate } from "@tanstack/react-router"
import type { PaginationState, RowSelectionState } from "@tanstack/react-table"
import { useState } from "react"

import { AdminEnvironmentsService } from "@/client"
import {
  type AdminEnvFilters,
  AdminEnvFiltersBar,
  EMPTY_ADMIN_ENV_FILTERS,
  hasActiveAdminEnvFilters,
} from "@/components/Admin/Environments/AdminEnvFiltersBar"
import { AdminEnvStaleBanner } from "@/components/Admin/Environments/AdminEnvStaleBanner"
import {
  AdminEnvTable,
  TRANSITIONAL_STATUSES,
} from "@/components/Admin/Environments/AdminEnvTable"
import { AdminTemplatesCard } from "@/components/Admin/Environments/AdminTemplatesCard"
import { DEFAULT_PAGE_SIZE } from "@/components/Common/DataTablePagination"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import PendingItems from "@/components/Pending/PendingItems"
import useCustomToast from "@/hooks/useCustomToast"
import { EventTypes, useEventSubscription } from "@/hooks/useEventBus"

/**
 * The whole filtered list, paged in the browser — the backend's maximum.
 *
 * Paging on the server would save it little (staleness and in-use are computed
 * for every environment before it slices), and "Select all stale" and the bulk
 * rebuild have to reach every matching row, not the one page on screen.
 */
const FETCH_LIMIT = 500

function buildQueryKey(filters: AdminEnvFilters) {
  return ["admin", "agent-environments", filters] as const
}

function buildQueryFn(filters: AdminEnvFilters) {
  return () =>
    AdminEnvironmentsService.listAdminEnvironments({
      template: filters.template ?? undefined,
      status: filters.status ?? undefined,
      isStale: filters.isStale ?? undefined,
      inUse: filters.inUse ?? undefined,
      updateAvailable: filters.updateAvailable ?? undefined,
      imageVersion: filters.imageVersion ?? undefined,
      opencodeVersion: filters.opencodeVersion ?? undefined,
      claudeCodeVersion: filters.claudeCodeVersion ?? undefined,
      versionsCurrent: filters.versionsCurrent ?? undefined,
      search: filters.search || undefined,
      skip: 0,
      limit: FETCH_LIMIT,
    })
}

/**
 * The Environments tab of admin › Agent Environments: stale banner,
 * Templates card, filters, summary line and the environments table. Its own
 * loading and error states, so the Logs tab never waits on this 500-row read;
 * the query, its poll and the status-event invalidation run only while the
 * tab is showing.
 */
export function EnvironmentsTab({ active }: { active: boolean }) {
  const queryClient = useQueryClient()
  const navigate = useNavigate()
  const { showSuccessToast, showErrorToast } = useCustomToast()

  const [filters, setFilters] = useState<AdminEnvFilters>(
    EMPTY_ADMIN_ENV_FILTERS,
  )

  // Selection state is lifted here so the stale banner's "Select all stale"
  // button can programmatically select stale rows without touching filters
  // (which would trigger a refetch and hide the banner).
  const [rowSelection, setRowSelection] = useState<RowSelectionState>({})

  const [pagination, setPagination] = useState<PaginationState>({
    pageIndex: 0,
    pageSize: DEFAULT_PAGE_SIZE,
  })

  // ── Main data query ──────────────────────────────────────────────────────
  const { data, isError, error, refetch } = useQuery({
    queryKey: buildQueryKey(filters),
    queryFn: buildQueryFn(filters),
    staleTime: 30_000,
    // A filter change keeps the page (banner, Templates card, toolbar) on
    // screen while the new list loads; the full-page pending state is for the
    // first load only, or the control just used would unmount under the hand.
    placeholderData: keepPreviousData,
    refetchInterval: active ? 60_000 : false,
    enabled: active,
  })

  // ── Bulk rebuild mutation ────────────────────────────────────────────────
  const bulkRebuildMutation = useMutation({
    mutationFn: (envIds: string[]) =>
      AdminEnvironmentsService.bulkRebuildEnvironments({
        requestBody: { environment_ids: envIds },
      }),
    onSuccess: (result) => {
      const queued = result.queued_environment_ids.length
      const skipped = result.skipped.length
      const parts: string[] = []
      if (queued > 0)
        parts.push(
          `Rebuild queued for ${queued} environment${queued !== 1 ? "s" : ""}`,
        )
      if (skipped > 0) parts.push(`${skipped} skipped`)
      const batchId = result.batch_id
      showSuccessToast(
        parts.join(". "),
        batchId
          ? {
              action: {
                label: "View logs",
                onClick: () =>
                  void navigate({
                    to: "/admin/agent-envs",
                    search: { batch: batchId },
                    hash: "logs",
                  }),
              },
            }
          : undefined,
      )
      setRowSelection({})
      void queryClient.invalidateQueries({
        queryKey: ["admin", "agent-environments"],
      })
    },
    onError: () => {
      showErrorToast("Failed to queue rebuild. Please try again.")
    },
  })

  // ── WebSocket: invalidate on environment status changes ──────────────────
  useEventSubscription(
    EventTypes.ENVIRONMENT_STATUS_CHANGED,
    () => {
      void queryClient.invalidateQueries({
        queryKey: ["admin", "agent-environments"],
      })
    },
    active,
  )

  if (isError && !data) {
    return (
      <QueryErrorAlert
        error={error}
        fallback="Couldn't load environments"
        onRetry={() => void refetch()}
      />
    )
  }

  if (!data) {
    return <PendingItems />
  }

  const applyFilters = (next: AdminEnvFilters) => {
    setFilters(next)
    setPagination((p) => ({ ...p, pageIndex: 0 }))
  }

  // From the Templates card: this template's outdated environments, keeping
  // whatever else the admin has narrowed by.
  const handleShowOutdated = (envName: string) => {
    applyFilters({ ...filters, template: envName, versionsCurrent: false })
  }

  const handleSelectAllStale = () => {
    // Build a RowSelectionState selecting every stale row that is not in a
    // transitional status (those rows have selection disabled in the table).
    // We intentionally do not touch filters.isStale — doing so would refetch
    // the list and hide the banner via the `!filters.isStale` guard below.
    const selection: RowSelectionState = {}
    for (const env of data.data) {
      if (env.is_stale && !TRANSITIONAL_STATUSES.has(env.status)) {
        selection[env.id] = true
      }
    }
    setRowSelection(selection)
  }

  return (
    <div className="space-y-4">
      {/* Stale banner — hidden when the list is already filtered to stale-only
          (otherwise the banner would read "42 of 42" and be noise) */}
      {!filters.isStale && (
        <AdminEnvStaleBanner
          staleCount={data.stale_count}
          totalCount={data.count}
          onSelectAllStale={handleSelectAllStale}
        />
      )}

      {/* Templates — always the unfiltered summary */}
      <AdminTemplatesCard
        templates={data.templates}
        onShowOutdated={handleShowOutdated}
      />

      {/* Filters */}
      <AdminEnvFiltersBar
        data={data}
        filters={filters}
        onFiltersChange={applyFilters}
      />

      {/* Summary counts */}
      <div className="flex items-center gap-4 text-xs text-muted-foreground">
        <span>
          <strong>{data.count}</strong> environments
        </span>
        {data.stale_count > 0 && (
          <span className="text-orange-600 dark:text-orange-400">
            <strong>{data.stale_count}</strong> stale
          </span>
        )}
        {(data.outdated_count ?? 0) > 0 && (
          <span className="text-warning">
            <strong>{data.outdated_count}</strong> outdated
          </span>
        )}
        {data.in_use_count > 0 && (
          <span className="text-blue-600 dark:text-blue-400">
            <strong>{data.in_use_count}</strong> in use
          </span>
        )}
        {data.count > data.data.length && (
          <span>
            Only the first <strong>{data.data.length}</strong> are listed —
            narrow the filters to reach the rest
          </span>
        )}
      </div>

      {/* Table */}
      <AdminEnvTable
        data={data.data}
        onRebuildSelected={async (ids) => {
          await bulkRebuildMutation.mutateAsync(ids)
        }}
        isRebuildPending={bulkRebuildMutation.isPending}
        rowSelection={rowSelection}
        onRowSelectionChange={setRowSelection}
        pagination={pagination}
        onPaginationChange={setPagination}
        onClearFilters={
          hasActiveAdminEnvFilters(filters)
            ? () => applyFilters(EMPTY_ADMIN_ENV_FILTERS)
            : undefined
        }
      />
    </div>
  )
}
