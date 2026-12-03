import type { RowStatusTone } from "@/components/Common/ListRow"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { cn } from "@/lib/utils"
import { statusLabel, statusTone } from "./envAuditLabels"

/** The same four colours as `ListRow`'s leading dot. */
const TONE_DOT: Record<RowStatusTone, string> = {
  on: "bg-success",
  off: "bg-muted-foreground/40",
  warning: "bg-warning",
  error: "bg-destructive",
}

/**
 * An audit row's status as a bare dot — for the places that are not a
 * `ListRow` (a table cell, the details dialog's title). The wording is the
 * `sr-only` label and, unless `tooltip` is off, the tooltip.
 */
export function AuditStatusDot({
  status,
  tooltip = true,
}: {
  status: string
  tooltip?: boolean
}) {
  const label = statusLabel(status)
  const dot = (
    <span className="flex shrink-0 items-center">
      <span
        className={cn("h-2 w-2 rounded-full", TONE_DOT[statusTone(status)])}
      />
      <span className="sr-only">{label}</span>
    </span>
  )
  if (!tooltip) return dot
  return (
    <Tooltip>
      <TooltipTrigger asChild>{dot}</TooltipTrigger>
      <TooltipContent side="top" className="text-xs">
        {label}
      </TooltipContent>
    </Tooltip>
  )
}
