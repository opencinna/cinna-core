import type { ColumnDef } from "@tanstack/react-table"
import { Eye, Layers, ScrollText } from "lucide-react"

import type { AgentEnvActionLogPublic } from "@/client"
import { RowFlag } from "@/components/Common/ListRow"
import { RelativeTime } from "@/components/Common/RelativeTime"
import { AuditStatusDot } from "@/components/Environments/AuditLog/AuditStatusDot"
import {
  actionLabel,
  actorDisplay,
  formatDuration,
  OUTPUT_FLAG_LABEL,
  READ_FLAG_LABEL,
  shortId,
  triggerLabel,
} from "@/components/Environments/AuditLog/envAuditLabels"

function OperationCell({
  log,
  onOpen,
}: {
  log: AgentEnvActionLogPublic
  onOpen: (log: AgentEnvActionLogPublic) => void
}) {
  return (
    <div className="flex min-w-0 items-center gap-2">
      <AuditStatusDot status={log.status} />
      {/* The keyboard path to the dialog the whole row opens on click. */}
      <button
        type="button"
        className="min-w-0 truncate rounded text-left text-sm font-medium hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
        onClick={() => onOpen(log)}
      >
        {actionLabel(log.action)}
      </button>
      <span className="flex shrink-0 items-center gap-1.5">
        {log.batch_id && (
          <RowFlag
            icon={Layers}
            label={`Part of batch ${shortId(log.batch_id)}`}
          />
        )}
        {log.has_output && (
          <RowFlag icon={ScrollText} label={OUTPUT_FLAG_LABEL} />
        )}
        {log.kind === "read" && <RowFlag icon={Eye} label={READ_FLAG_LABEL} />}
      </span>
    </div>
  )
}

/** The Logs tab's five columns. `onOpen` opens the operation's details. */
export function buildAgentEnvLogColumns(
  onOpen: (log: AgentEnvActionLogPublic) => void,
): ColumnDef<AgentEnvActionLogPublic>[] {
  return [
    {
      id: "time",
      header: "Time",
      meta: { className: "w-28" },
      cell: ({ row }) => (
        <RelativeTime
          timestamp={row.original.executed_at}
          showTooltip
          className="cursor-default text-xs whitespace-nowrap text-muted-foreground"
        />
      ),
    },
    {
      id: "operation",
      header: "Operation",
      cell: ({ row }) => <OperationCell log={row.original} onOpen={onOpen} />,
    },
    {
      id: "environment",
      header: "Environment",
      meta: { className: "w-[30%]" },
      cell: ({ row }) => {
        const log = row.original
        const second = [log.instance_name, log.owner_email]
          .filter(Boolean)
          .join(" · ")
        return (
          <div className="min-w-0">
            {log.agent_name && (
              <p className="truncate text-sm font-medium">{log.agent_name}</p>
            )}
            {second && (
              <p className="truncate text-xs text-muted-foreground">{second}</p>
            )}
          </div>
        )
      },
    },
    {
      id: "trigger",
      header: "Triggered by",
      meta: { className: "w-[22%]" },
      cell: ({ row }) => {
        const log = row.original
        return (
          <div className="min-w-0">
            <p className="truncate text-sm">{triggerLabel(log.trigger)}</p>
            <p className="truncate text-xs text-muted-foreground">
              {actorDisplay(log.actor_type, log.actor_label)}
            </p>
          </div>
        )
      },
    },
    {
      id: "duration",
      header: () => <span className="block text-right">Duration</span>,
      meta: { className: "w-20 hidden lg:table-cell" },
      cell: ({ row }) => {
        const log = row.original
        const text =
          log.status === "in_progress"
            ? "Running"
            : formatDuration(log.duration_ms)
        return text ? (
          <span className="block text-right text-xs tabular-nums whitespace-nowrap text-muted-foreground">
            {text}
          </span>
        ) : null
      },
    },
  ]
}
