import { CheckCircle2, Circle, Loader2, XCircle } from "lucide-react"
import type { ReactNode } from "react"

import type { CapabilityProgressStep } from "@/client"
import { stepLabel } from "@/utils/capabilities"

const GLYPH: Record<CapabilityProgressStep["status"], ReactNode> = {
  pending: <Circle className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />,
  running: (
    <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-muted-foreground" />
  ),
  done: <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-success" />,
  failed: <XCircle className="h-3.5 w-3.5 shrink-0 text-destructive" />,
}

const STATUS_WORD: Record<CapabilityProgressStep["status"], string> = {
  pending: "Pending",
  running: "In progress",
  done: "Done",
  failed: "Failed",
}

/** The install's steps, one line each, in the order the server runs them. */
export function CapabilityProgress({
  steps,
}: {
  steps: CapabilityProgressStep[]
}) {
  const lines =
    steps.length > 0
      ? steps
      : [{ step: "Starting", status: "running" as const, detail: null }]
  return (
    <ul className="space-y-1 text-xs" aria-live="polite">
      {lines.map((s) => (
        <li key={s.step} className="flex min-w-0 items-center gap-2">
          {GLYPH[s.status]}
          <span className="sr-only">{STATUS_WORD[s.status]}:</span>
          <span className="min-w-0 break-words">
            {stepLabel(s.step)}
            {s.detail && (
              <span className="text-muted-foreground"> · {s.detail}</span>
            )}
          </span>
        </li>
      ))}
    </ul>
  )
}
