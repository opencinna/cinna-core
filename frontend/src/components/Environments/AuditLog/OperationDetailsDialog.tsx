import { useQuery } from "@tanstack/react-query"
import { FileText, Info, ListTree, ScrollText } from "lucide-react"
import { useRef } from "react"

import {
  AdminEnvironmentsService,
  type AgentEnvActionLogDetailPublic,
  type AgentEnvActionLogPublic,
  EnvironmentsService,
} from "@/client"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import { RelativeTime } from "@/components/Common/RelativeTime"
import {
  SEGMENTED_DIALOG_PANEL_CLASS,
  SEGMENTED_LIST_CLASS,
  SEGMENTED_TRIGGER_CLASS,
} from "@/components/Common/SegmentedTabs"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Skeleton } from "@/components/ui/skeleton"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { cn } from "@/lib/utils"
import { AuditStatusDot } from "./AuditStatusDot"
import { auditPollInterval } from "./auditPolling"
import { actionLabel } from "./envAuditLabels"
import {
  OperationFactList,
  OperationRequestDetails,
  type OperationScope,
  OperationVersions,
} from "./OperationFacts"
import { OperationDetailPane, OperationOutputPane } from "./OperationOutputPane"
import { OperationStepsList } from "./OperationStepsList"

export type OperationDetailsSource =
  | { kind: "admin" }
  | { kind: "owner"; environmentId: string }

interface OperationDetailsDialogProps {
  /** The row to show; `null` closes the dialog. */
  logId: string | null
  onOpenChange: (open: boolean) => void
  source: OperationDetailsSource
  /** The clicked row, so the header renders before the detail arrives. */
  initialRow?: AgentEnvActionLogPublic | null
  /** Admin only: narrow the Logs list to an env or a batch (chained close). */
  onScopeTo?: (scope: OperationScope) => void
}

/** Window output first, then the pre-removal tail. */
const SOURCE_ORDER: Record<string, number> = { window: 0, pre_removal_tail: 1 }

function fetchDetail(
  source: OperationDetailsSource,
  logId: string,
): Promise<AgentEnvActionLogDetailPublic> {
  return source.kind === "admin"
    ? AdminEnvironmentsService.getAdminActionLogDetail({ logId })
    : EnvironmentsService.getEnvironmentActionLogDetail({
        environmentId: source.environmentId,
        logId,
      })
}

/**
 * One operation on an environment — who, why, how long, which versions
 * changed, which steps ran, and the container output — read-only.
 *
 * One component for both readers: the admin Logs tab and the owner's
 * environment history. The owner view hides only the Owner fact (they are the
 * owner) and the batch; the actor, admin reads and output are shown to both.
 * Facts and the documents (detail, output) are split by segmented tabs, and
 * an inactive tab unmounts.
 */
export function OperationDetailsDialog({
  logId,
  onOpenChange,
  source,
  initialRow,
  onScopeTo,
}: OperationDetailsDialogProps) {
  const open = logId !== null
  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["env-audit-detail", source.kind, logId],
    queryFn: () => fetchDetail(source, logId as string),
    enabled: open,
    // Fresh on every open, and followed every 5 s until the op finishes
    // (the Output tab appears only once output capture completes).
    staleTime: 0,
    refetchInterval: (query) =>
      auditPollInterval(query.state.data ? [query.state.data.log] : undefined),
  })

  // Kept through the close animation, so the header does not blank out
  // while the dialog fades.
  const lastLog = useRef<AgentEnvActionLogPublic | null>(null)
  const current = data?.log ?? (initialRow?.id === logId ? initialRow : null)
  if (current) lastLog.current = current
  const log = open ? current : lastLog.current
  const title = log
    ? [actionLabel(log.action), log.instance_name].filter(Boolean).join(" · ")
    : "Operation"

  const scopeTo = onScopeTo
    ? (scope: OperationScope) => {
        onOpenChange(false)
        onScopeTo(scope)
      }
    : undefined

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        className="max-h-[85vh] overflow-x-hidden overflow-y-auto sm:max-w-3xl [&>*]:min-w-0"
        onOpenAutoFocus={(e) => {
          e.preventDefault()
          ;(e.currentTarget as HTMLElement | null)?.focus()
        }}
      >
        <DialogHeader>
          <DialogTitle className="flex min-w-0 items-center gap-2">
            {log && <AuditStatusDot status={log.status} tooltip={false} />}
            <span className="truncate">{title}</span>
          </DialogTitle>
          <DialogDescription>
            {log ? (
              <>
                {log.agent_name && <>{log.agent_name} · </>}
                <RelativeTime timestamp={log.executed_at} showTooltip />
              </>
            ) : (
              "Loading…"
            )}
          </DialogDescription>
        </DialogHeader>

        {isError ? (
          <QueryErrorAlert
            error={error}
            fallback="Couldn't load this operation"
            onRetry={() => void refetch()}
          />
        ) : isLoading || !data ? (
          <div className="space-y-2">
            {Array.from({ length: 6 }, (_, i) => (
              <Skeleton key={i} className="h-5 w-full" />
            ))}
          </div>
        ) : (
          <OperationDetailsBody
            key={data.log.id}
            detail={data}
            showOwner={source.kind === "admin"}
            onScopeTo={scopeTo}
          />
        )}
      </DialogContent>
    </Dialog>
  )
}

function OperationDetailsBody({
  detail,
  showOwner,
  onScopeTo,
}: {
  detail: AgentEnvActionLogDetailPublic
  showOwner: boolean
  onScopeTo?: (scope: OperationScope) => void
}) {
  const { log, steps } = detail
  const outputs = [...detail.outputs].sort(
    (a, b) => (SOURCE_ORDER[a.source] ?? 9) - (SOURCE_ORDER[b.source] ?? 9),
  )
  const detailText = log.detail || ""

  return (
    <Tabs defaultValue="details" className="min-w-0 gap-4">
      <TabsList className={cn(SEGMENTED_LIST_CLASS, "flex-wrap")}>
        <TabsTrigger value="details" className={SEGMENTED_TRIGGER_CLASS}>
          <Info className="h-3.5 w-3.5" />
          Details
        </TabsTrigger>
        {steps.length > 0 && (
          <TabsTrigger value="steps" className={SEGMENTED_TRIGGER_CLASS}>
            <ListTree className="h-3.5 w-3.5" />
            Steps ({steps.length})
          </TabsTrigger>
        )}
        {detailText && (
          <TabsTrigger value="detail" className={SEGMENTED_TRIGGER_CLASS}>
            <FileText className="h-3.5 w-3.5" />
            Detail
          </TabsTrigger>
        )}
        {outputs.length > 0 && (
          <TabsTrigger value="output" className={SEGMENTED_TRIGGER_CLASS}>
            <ScrollText className="h-3.5 w-3.5" />
            Output
          </TabsTrigger>
        )}
      </TabsList>

      <TabsContent value="details" className={SEGMENTED_DIALOG_PANEL_CLASS}>
        <OperationFactList
          log={log}
          showOwner={showOwner}
          onScopeTo={onScopeTo}
        />
        <OperationVersions log={log} />
        {log.summary && (
          <section className="space-y-1">
            <h3 className="text-sm font-medium">Summary</h3>
            <p className="text-sm break-words whitespace-pre-wrap">
              {log.summary}
            </p>
          </section>
        )}
        <OperationRequestDetails log={log} />
      </TabsContent>

      {steps.length > 0 && (
        <TabsContent value="steps" className={SEGMENTED_DIALOG_PANEL_CLASS}>
          <OperationStepsList root={log} steps={steps} />
        </TabsContent>
      )}

      {detailText && (
        <TabsContent value="detail" className={SEGMENTED_DIALOG_PANEL_CLASS}>
          <OperationDetailPane
            detail={detailText}
            isError={log.status === "error"}
          />
        </TabsContent>
      )}

      {outputs.length > 0 && (
        <TabsContent value="output" className={SEGMENTED_DIALOG_PANEL_CLASS}>
          <OperationOutputPane outputs={outputs} />
        </TabsContent>
      )}
    </Tabs>
  )
}
