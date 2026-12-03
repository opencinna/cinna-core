import { ChevronDown } from "lucide-react"
import { useState } from "react"

import type { AgentEnvActionLogPublic } from "@/client"
import { ListRow, ListRowGroup, RowInfo } from "@/components/Common/ListRow"
import { parseTimestamp } from "@/components/Common/RelativeTime"
import { Button } from "@/components/ui/button"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { cn } from "@/lib/utils"
import {
  actionLabel,
  formatDuration,
  statusLabel,
  statusTone,
  triggerLabel,
} from "./envAuditLabels"

/** "+12.4 s" — how long after the operation started this step ran. */
function offsetFrom(
  rootStartedAt: string | null | undefined,
  step: AgentEnvActionLogPublic,
): string | null {
  const root = rootStartedAt ? parseTimestamp(rootStartedAt) : null
  const at = parseTimestamp(step.started_at || step.executed_at)
  if (!root || !at) return null
  const offset = formatDuration(Math.max(0, at.getTime() - root.getTime()))
  return offset ? `+${offset}` : null
}

function fullTime(timestamp: string): string | null {
  const date = parseTimestamp(timestamp)
  return date
    ? date.toLocaleString("en-US", {
        month: "short",
        day: "numeric",
        hour: "numeric",
        minute: "2-digit",
        second: "2-digit",
      })
    : null
}

function StepRow({
  step,
  root,
  defaultOpen,
}: {
  step: AgentEnvActionLogPublic
  root: AgentEnvActionLogPublic
  defaultOpen: boolean
}) {
  const [open, setOpen] = useState(defaultOpen)
  const body = [step.summary, step.detail].filter(Boolean).join("\n\n")
  const meta = [
    offsetFrom(root.started_at || root.executed_at, step),
    formatDuration(step.duration_ms),
  ]
    .filter(Boolean)
    .join(" · ")
  const hint = open ? "Hide output" : "Show output"

  return (
    <div>
      <ListRow
        status={{
          tone: statusTone(step.status),
          label: statusLabel(step.status),
        }}
        title={actionLabel(step.action)}
        meta={meta || undefined}
        flags={
          <RowInfo
            facts={[
              fullTime(step.executed_at),
              step.trigger &&
                step.trigger !== root.trigger &&
                `Triggered by ${triggerLabel(step.trigger)}`,
            ]}
          />
        }
      >
        {body && (
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                variant="ghost"
                size="icon"
                className="h-7 w-7"
                aria-expanded={open}
                aria-label={`${hint}: ${actionLabel(step.action)}`}
                onClick={() => setOpen((v) => !v)}
              >
                <ChevronDown
                  className={cn(
                    "h-3.5 w-3.5 transition-transform",
                    open && "rotate-180",
                  )}
                />
              </Button>
            </TooltipTrigger>
            <TooltipContent side="top" className="text-xs">
              {hint}
            </TooltipContent>
          </Tooltip>
        )}
      </ListRow>
      {open && body && (
        <pre
          className={cn(
            "mx-2 mb-2 max-h-60 overflow-auto rounded-md bg-muted p-2 font-mono text-xs break-words whitespace-pre-wrap",
            step.status === "error" && "border border-destructive/40",
          )}
        >
          {body}
        </pre>
      )}
    </div>
  )
}

/** The steps of one operation, in the order they ran. */
export function OperationStepsList({
  root,
  steps,
}: {
  root: AgentEnvActionLogPublic
  steps: AgentEnvActionLogPublic[]
}) {
  const failedStepId =
    typeof root.meta?.failed_step_id === "string"
      ? root.meta.failed_step_id
      : null
  const ordered = [...steps].sort(
    (a, b) =>
      (parseTimestamp(a.executed_at)?.getTime() ?? 0) -
      (parseTimestamp(b.executed_at)?.getTime() ?? 0),
  )

  return (
    <ListRowGroup>
      {ordered.map((step) => (
        <StepRow
          key={step.id}
          step={step}
          root={root}
          defaultOpen={step.id === failedStepId}
        />
      ))}
    </ListRowGroup>
  )
}
