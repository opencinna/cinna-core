import { useInfiniteQuery } from "@tanstack/react-query"
import { History } from "lucide-react"
import { useState } from "react"
import type { AgentEnvActionLogPublic } from "@/client"
import { EnvironmentsService } from "@/client"
import { ListRowGroup } from "@/components/Common/ListRow"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Label } from "@/components/ui/label"
import { LoadingButton } from "@/components/ui/loading-button"
import { Skeleton } from "@/components/ui/skeleton"
import { Switch } from "@/components/ui/switch"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import useAuth from "@/hooks/useAuth"
import { auditPollInterval } from "./AuditLog/auditPolling"
import { EnvHistoryRow } from "./AuditLog/EnvHistoryRow"
import {
  NOISE_TOGGLE_HINT,
  NOISE_TOGGLE_LABEL,
} from "./AuditLog/envAuditLabels"
import { OperationDetailsDialog } from "./AuditLog/OperationDetailsDialog"

const PAGE_SIZE = 25

interface EnvironmentActionLogsModalProps {
  environmentId: string
  /** Shown in the description; the card's instance name. */
  instanceName?: string
  open: boolean
  onOpenChange: (open: boolean) => void
}

/**
 * The owner's environment history: every operation on this environment,
 * newest first, including who did it (the owner, an admin, the scheduler).
 * Opened from the card's ⋯ menu at any time and from the critical block's
 * "Show details". Each row opens the shared operation details dialog — the
 * read-only drill-down, so the history never expands rows in place.
 *
 * Kept under its old name so both entry points keep working.
 */
export function EnvironmentActionLogsModal({
  environmentId,
  instanceName,
  open,
  onOpenChange,
}: EnvironmentActionLogsModalProps) {
  const { user } = useAuth()
  const [includeNoise, setIncludeNoise] = useState(false)
  const [selected, setSelected] = useState<AgentEnvActionLogPublic | null>(null)

  const {
    data,
    isPending,
    isError,
    error,
    refetch,
    fetchNextPage,
    hasNextPage,
    isFetchingNextPage,
  } = useInfiniteQuery({
    queryKey: ["env-action-logs", environmentId, "history", includeNoise],
    queryFn: ({ pageParam }) =>
      EnvironmentsService.getEnvironmentActionLogs({
        environmentId,
        rootsOnly: true,
        includeNoise,
        skip: pageParam,
        limit: PAGE_SIZE,
      }),
    initialPageParam: 0,
    getNextPageParam: (lastPage, pages) => {
      const loaded = pages.reduce((n, page) => n + page.data.length, 0)
      return loaded < lastPage.count && lastPage.data.length > 0
        ? loaded
        : undefined
    },
    enabled: open && !!environmentId,
    // Poll every 5 s while any loaded row is running or awaiting its output.
    refetchInterval: (query) =>
      auditPollInterval(query.state.data?.pages.flatMap((page) => page.data)),
  })

  // Offset paging can repeat a row when a new root arrives between pages.
  const logs = [
    ...new Map(
      (data?.pages.flatMap((page) => page.data) ?? []).map((log) => [log.id, log]),
    ).values(),
  ]
  const currentUserId = user && "id" in user ? user.id : null

  return (
    <>
      <Dialog open={open} onOpenChange={onOpenChange}>
        <DialogContent className="max-h-[85vh] overflow-x-hidden overflow-y-auto sm:max-w-2xl [&>*]:min-w-0">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <History className="h-5 w-5" />
              Environment history
            </DialogTitle>
            <DialogDescription>
              {instanceName
                ? `Operations on ${instanceName}, newest first.`
                : "Operations on this environment, newest first."}
            </DialogDescription>
          </DialogHeader>

          <div className="flex items-center justify-end gap-2">
            <Switch
              id={`env-history-noise-${environmentId}`}
              checked={includeNoise}
              onCheckedChange={setIncludeNoise}
            />
            <Tooltip>
              <TooltipTrigger asChild>
                <Label
                  htmlFor={`env-history-noise-${environmentId}`}
                  className="text-sm font-normal"
                >
                  {NOISE_TOGGLE_LABEL}
                </Label>
              </TooltipTrigger>
              <TooltipContent side="top" className="max-w-xs text-xs">
                {NOISE_TOGGLE_HINT}
              </TooltipContent>
            </Tooltip>
          </div>

          {isError && !data ? (
            <QueryErrorAlert
              error={error}
              fallback="Couldn't load the history"
              onRetry={() => void refetch()}
            />
          ) : isPending ? (
            <div className="space-y-1">
              {Array.from({ length: 5 }, (_, i) => (
                <Skeleton key={i} className="h-[48px] w-full rounded-md" />
              ))}
            </div>
          ) : logs.length === 0 ? (
            <div className="flex flex-col items-center gap-1 py-6 text-sm text-muted-foreground">
              {includeNoise ? (
                <p>No operations recorded for this environment yet.</p>
              ) : (
                <>
                  <p>Only routine events so far.</p>
                  <Button
                    variant="link"
                    size="sm"
                    className="h-auto px-0"
                    onClick={() => setIncludeNoise(true)}
                  >
                    {NOISE_TOGGLE_LABEL}
                  </Button>
                </>
              )}
            </div>
          ) : (
            <div className="space-y-2">
              <div className="max-h-[60vh] overflow-y-auto pr-2">
                <ListRowGroup className="mx-0">
                  {logs.map((log) => (
                    <EnvHistoryRow
                      key={log.id}
                      log={log}
                      currentUserId={currentUserId}
                      onOpen={setSelected}
                    />
                  ))}
                </ListRowGroup>
              </div>
              {hasNextPage && (
                <div className="flex justify-center">
                  <LoadingButton
                    variant="ghost"
                    size="sm"
                    loading={isFetchingNextPage}
                    onClick={() => void fetchNextPage()}
                  >
                    Load older
                  </LoadingButton>
                </div>
              )}
            </div>
          )}
        </DialogContent>
      </Dialog>

      <OperationDetailsDialog
        logId={selected?.id ?? null}
        initialRow={selected}
        onOpenChange={(next) => {
          if (!next) setSelected(null)
        }}
        source={{ kind: "owner", environmentId }}
      />
    </>
  )
}
