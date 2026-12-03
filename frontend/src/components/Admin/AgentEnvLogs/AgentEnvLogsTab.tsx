import {
  keepPreviousData,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query"
import { X } from "lucide-react"
import { useCallback, useEffect, useMemo, useState } from "react"

import {
  AdminEnvironmentsService,
  type AgentEnvActionLogPublic,
} from "@/client"
import { DataTable } from "@/components/Common/DataTable"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import { auditRowIsRunning } from "@/components/Environments/AuditLog/auditPolling"
import {
  actionLabel,
  actorTypeLabel,
  NOISE_TOGGLE_HINT,
  NOISE_TOGGLE_LABEL,
  shortId,
  statusLabel,
  triggerLabel,
} from "@/components/Environments/AuditLog/envAuditLabels"
import { OperationDetailsDialog } from "@/components/Environments/AuditLog/OperationDetailsDialog"
import type { OperationScope } from "@/components/Environments/AuditLog/OperationFacts"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Skeleton } from "@/components/ui/skeleton"
import { Switch } from "@/components/ui/switch"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { EventTypes, useEventSubscription } from "@/hooks/useEventBus"
import {
  AgentEnvLogFilterMenu,
  ALL,
  type FilterFacet,
} from "./AgentEnvLogFilterMenu"
import { buildAgentEnvLogColumns } from "./agentEnvLogColumns"

const PAGE_SIZE = 50
export const ENV_AUDIT_LOGS_QUERY_PREFIX = ["admin", "env-audit-logs"] as const

const PERIODS = [
  { value: "1h", label: "Last hour", ms: 60 * 60 * 1000 },
  { value: "24h", label: "Last 24 hours", ms: 24 * 60 * 60 * 1000 },
  { value: "7d", label: "Last 7 days", ms: 7 * 24 * 60 * 60 * 1000 },
] as const

interface Facets {
  period: string
  status: string
  action: string
  trigger: string
  actorType: string
}

const EMPTY_FACETS: Facets = {
  period: ALL,
  status: ALL,
  action: ALL,
  trigger: ALL,
  actorType: ALL,
}

const one = (value: string) => (value === ALL ? undefined : [value])

interface AgentEnvLogsTabProps {
  /** Whether `#logs` is showing; nothing is fetched otherwise. */
  active: boolean
  /** Scope from the URL (`?env=` / `?batch=`). */
  env?: string
  batch?: string
  /** Replace the URL scope (both params), keeping `#logs`. */
  onScopeChange: (scope: OperationScope) => void
}

/**
 * Every operation on every environment, newest first (admin › Agent
 * Environments › Logs). Server-paged; one Filters menu; routine events hidden
 * unless the switch says otherwise, and sent explicitly either way.
 */
export function AgentEnvLogsTab({
  active,
  env,
  batch,
  onScopeChange,
}: AgentEnvLogsTabProps) {
  const queryClient = useQueryClient()
  const [facets, setFacets] = useState<Facets>(EMPTY_FACETS)
  const [searchInput, setSearchInput] = useState("")
  const [search, setSearch] = useState("")
  const [includeNoise, setIncludeNoise] = useState(false)
  const [pageIndex, setPageIndex] = useState(0)
  const [selected, setSelected] = useState<AgentEnvActionLogPublic | null>(null)

  // A new scope from the URL starts over at the first page.
  // biome-ignore lint/correctness/useExhaustiveDependencies: reset on scope change only
  useEffect(() => setPageIndex(0), [env, batch])

  // 300 ms debounce; the list goes back to page 1 when the term lands.
  useEffect(() => {
    if (searchInput === search) return
    const handle = setTimeout(() => {
      setSearch(searchInput)
      setPageIndex(0)
    }, 300)
    return () => clearTimeout(handle)
  }, [searchInput, search])

  const setFacet = (key: keyof Facets) => (next: string) => {
    setFacets((f) => ({ ...f, [key]: next }))
    setPageIndex(0)
  }

  const toggleNoise = (next: boolean) => {
    setIncludeNoise(next)
    setPageIndex(0)
  }

  const { data: catalog } = useQuery({
    queryKey: [...ENV_AUDIT_LOGS_QUERY_PREFIX, "catalog"],
    queryFn: () => AdminEnvironmentsService.getAdminActionLogCatalog(),
    staleTime: Number.POSITIVE_INFINITY,
    enabled: active,
  })

  const params = {
    ...facets,
    env,
    batch,
    search,
    includeNoise,
    pageIndex,
  }
  const { data, isPending, isError, error, refetch } = useQuery({
    queryKey: [...ENV_AUDIT_LOGS_QUERY_PREFIX, "list", params],
    queryFn: () => {
      const period = PERIODS.find((p) => p.value === facets.period)
      return AdminEnvironmentsService.listAdminActionLogs({
        status: one(facets.status),
        action: one(facets.action),
        trigger: one(facets.trigger),
        actorType: one(facets.actorType),
        // A client-made instant, serialised as UTC — never a wire value.
        dateFrom: period
          ? new Date(Date.now() - period.ms).toISOString()
          : undefined,
        environmentId: env,
        batchId: batch,
        search: search || undefined,
        includeNoise,
        skip: pageIndex * PAGE_SIZE,
        limit: PAGE_SIZE,
      })
    },
    enabled: active,
    placeholderData: keepPreviousData,
    // Any loaded running row: poll every 5 s so it settles (page-agnostic,
    // rows are replaced in place). Otherwise only the first page follows
    // the fleet live at 30 s: on later pages new rows would shift the ones
    // being read.
    refetchInterval: (query) =>
      query.state.data?.data.some(auditRowIsRunning)
        ? 5_000
        : pageIndex === 0
          ? 30_000
          : false,
  })

  useEventSubscription(
    EventTypes.ENVIRONMENT_STATUS_CHANGED,
    () => {
      void queryClient.invalidateQueries({
        queryKey: [...ENV_AUDIT_LOGS_QUERY_PREFIX, "list", params],
      })
    },
    active && pageIndex === 0,
  )

  const openRow = useCallback(
    (row: AgentEnvActionLogPublic) => setSelected(row),
    [],
  )
  const columns = useMemo(() => buildAgentEnvLogColumns(openRow), [openRow])

  const options = (codes: string[] | undefined, label: (c: string) => string) =>
    (codes ?? []).map((code) => ({ value: code, label: label(code) }))

  const filterFacets: FilterFacet[] = [
    {
      key: "period",
      label: "Period",
      value: facets.period,
      options: PERIODS.map(({ value, label }) => ({ value, label })),
      onChange: setFacet("period"),
    },
    {
      key: "status",
      label: "Status",
      value: facets.status,
      options: options(catalog?.statuses, statusLabel),
      onChange: setFacet("status"),
    },
    {
      key: "action",
      label: "Action",
      value: facets.action,
      options: options(catalog?.actions, actionLabel),
      onChange: setFacet("action"),
      scroll: true,
    },
    {
      key: "trigger",
      label: "Triggered by",
      value: facets.trigger,
      options: options(catalog?.triggers, triggerLabel),
      onChange: setFacet("trigger"),
      scroll: true,
    },
    {
      key: "actorType",
      label: "Actor",
      value: facets.actorType,
      options: options(catalog?.actor_types, actorTypeLabel),
      onChange: setFacet("actorType"),
    },
  ]

  const hasFacets = Object.values(facets).some((v) => v !== ALL)
  const hasNarrowing = hasFacets || !!search
  const hasScope = !!env || !!batch

  const clearFilters = () => {
    setFacets(EMPTY_FACETS)
    setSearchInput("")
    setSearch("")
    setPageIndex(0)
  }
  const clearAll = () => {
    clearFilters()
    if (hasScope) onScopeChange({})
  }

  const first = data?.data[0]
  const envChipName =
    env && first && first.environment_id === env
      ? [first.agent_name, first.instance_name].filter(Boolean).join(" · ")
      : ""

  const scopeChips = (
    <>
      {env && (
        <ScopeChip
          label={
            envChipName
              ? `Environment: ${envChipName}`
              : `Environment ${shortId(env)}`
          }
          onRemove={() => onScopeChange({ batch })}
        />
      )}
      {batch && (
        <ScopeChip
          label={`Batch ${shortId(batch)}`}
          onRemove={() => onScopeChange({ env })}
        />
      )}
    </>
  )

  const emptyState = (
    <div className="flex flex-col items-center gap-2 py-6 text-sm text-muted-foreground">
      <p>
        {hasNarrowing || hasScope
          ? "No operations match these filters."
          : "No operations recorded yet."}
        {!includeNoise && " Routine events are hidden."}
      </p>
      <div className="flex items-center gap-2">
        {(hasNarrowing || hasScope) && (
          <Button variant="outline" size="sm" onClick={clearAll}>
            Clear filters
          </Button>
        )}
        {!includeNoise && (
          <Button
            variant="link"
            size="sm"
            className="h-auto px-0"
            onClick={() => toggleNoise(true)}
          >
            {NOISE_TOGGLE_LABEL}
          </Button>
        )}
      </div>
    </div>
  )

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <Input
            className="h-8 w-56"
            placeholder="Search agent, instance, owner or actor"
            aria-label="Search the logs"
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
          />
          <AgentEnvLogFilterMenu facets={filterFacets} />
          {hasNarrowing && (
            <Button variant="ghost" size="sm" onClick={clearFilters}>
              Clear
            </Button>
          )}
          {scopeChips}
        </div>
        <div className="flex items-center gap-2">
          <Switch
            id="env-logs-noise"
            checked={includeNoise}
            onCheckedChange={toggleNoise}
          />
          <Tooltip>
            <TooltipTrigger asChild>
              <Label htmlFor="env-logs-noise" className="text-sm font-normal">
                {NOISE_TOGGLE_LABEL}
              </Label>
            </TooltipTrigger>
            <TooltipContent side="top" className="max-w-xs text-xs">
              {NOISE_TOGGLE_HINT}
            </TooltipContent>
          </Tooltip>
        </div>
      </div>

      {isError && !data ? (
        <QueryErrorAlert
          error={error}
          fallback="Couldn't load the logs"
          onRetry={() => void refetch()}
        />
      ) : isPending || !data ? (
        <div className="space-y-1">
          {Array.from({ length: 8 }, (_, i) => (
            <Skeleton key={i} className="h-[48px] w-full rounded-md" />
          ))}
        </div>
      ) : (
        <DataTable
          columns={columns}
          data={data.data}
          getRowId={(row) => row.id}
          onRowClick={openRow}
          tableClassName="table-fixed"
          itemLabel="operations"
          emptyState={emptyState}
          serverPagination={{
            pageIndex,
            pageSize: PAGE_SIZE,
            total: data.count,
            onPageChange: setPageIndex,
          }}
        />
      )}

      <OperationDetailsDialog
        logId={selected?.id ?? null}
        initialRow={selected}
        onOpenChange={(open) => {
          if (!open) setSelected(null)
        }}
        source={{ kind: "admin" }}
        onScopeTo={(scope) => onScopeChange(scope)}
      />
    </div>
  )
}

function ScopeChip({
  label,
  onRemove,
}: {
  label: string
  onRemove: () => void
}) {
  return (
    <Badge variant="secondary" className="h-6 max-w-72 gap-1 pr-0.5">
      <span className="truncate">{label}</span>
      <Tooltip>
        <TooltipTrigger asChild>
          <button
            type="button"
            className="flex h-5 w-5 items-center justify-center rounded-full hover:bg-background/60 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
            aria-label={`Remove filter: ${label}`}
            onClick={onRemove}
          >
            <X className="h-3 w-3" />
          </button>
        </TooltipTrigger>
        <TooltipContent side="top" className="text-xs">
          Remove filter
        </TooltipContent>
      </Tooltip>
    </Badge>
  )
}
