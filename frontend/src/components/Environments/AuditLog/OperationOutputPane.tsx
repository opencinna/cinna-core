import { Copy, Scissors, ShieldCheck } from "lucide-react"
import { useState } from "react"

import type { AgentEnvActionOutputPublic } from "@/client"
import { RowFlag } from "@/components/Common/ListRow"
import { RelativeTime } from "@/components/Common/RelativeTime"
import { TooltipToggleItem } from "@/components/Common/TooltipToggleItem"
import { Button } from "@/components/ui/button"
import { ToggleGroup } from "@/components/ui/toggle-group"
import { cn } from "@/lib/utils"
import { formatBytes, outputSourceLabel } from "./envAuditLabels"
import { useCopyText } from "./useCopyText"

const SOURCE_HINTS: Record<string, string> = {
  window: "Container output from the time the operation ran",
  pre_removal_tail: "The last lines the container wrote before it was removed",
}

/** "Copy output" / "Copy detail" — the one copy button above a pane. */
export function CopyTextButton({
  text,
  label,
  what,
}: {
  text: string
  label: string
  what: string
}) {
  const copy = useCopyText()
  return (
    <Button variant="outline" size="sm" onClick={() => void copy(text, what)}>
      <Copy className="h-3.5 w-3.5" />
      {label}
    </Button>
  )
}

/** The operation's full `detail` (a traceback, a resolver log), copyable. */
export function OperationDetailPane({
  detail,
  isError,
}: {
  detail: string
  isError: boolean
}) {
  return (
    <div className="space-y-2">
      <div className="flex justify-end">
        <CopyTextButton text={detail} label="Copy detail" what="Detail" />
      </div>
      <pre
        className={cn(
          "max-h-[60vh] overflow-auto rounded-md bg-muted p-3 font-mono text-xs break-words whitespace-pre-wrap",
          isError && "border border-destructive/40",
        )}
      >
        {detail}
      </pre>
    </div>
  )
}

/** Docker output per source: during the operation, and before removal. */
export function OperationOutputPane({
  outputs,
}: {
  outputs: AgentEnvActionOutputPublic[]
}) {
  const [sourceId, setSourceId] = useState(outputs[0]?.id ?? "")
  const output = outputs.find((o) => o.id === sourceId) ?? outputs[0]
  if (!output) return null

  const size = formatBytes(output.byte_size)
  const redactions = output.redaction_hits

  return (
    <div className="space-y-2">
      {outputs.length > 1 && (
        <ToggleGroup
          type="single"
          variant="outline"
          size="sm"
          role="radiogroup"
          value={output.id}
          onValueChange={(next) => next && setSourceId(next)}
          aria-label="Which output to show"
        >
          {outputs.map((o) => (
            <TooltipToggleItem
              key={o.id}
              value={o.id}
              label={SOURCE_HINTS[o.source] || outputSourceLabel(o.source)}
            >
              {outputSourceLabel(o.source)}
            </TooltipToggleItem>
          ))}
        </ToggleGroup>
      )}

      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-1 text-xs text-muted-foreground">
          {output.container_name && (
            <span className="truncate font-mono">{output.container_name}</span>
          )}
          {output.container_name && <span aria-hidden>·</span>}
          <span>
            captured <RelativeTime timestamp={output.captured_at} showTooltip />
          </span>
          {size && (
            <>
              <span aria-hidden>·</span>
              <span>{size}</span>
            </>
          )}
          {output.truncated && (
            <RowFlag
              icon={Scissors}
              label="Truncated — only the last 2 000 lines (256 KB) are kept"
            />
          )}
          {redactions > 0 && (
            <RowFlag
              icon={ShieldCheck}
              label={`${redactions} secret${redactions === 1 ? "" : "s"} redacted`}
            />
          )}
        </div>
        <CopyTextButton
          text={output.content}
          label="Copy output"
          what="Output"
        />
      </div>

      <pre className="max-h-[55vh] overflow-auto rounded-md bg-muted p-3 font-mono text-xs whitespace-pre">
        {output.content}
      </pre>
    </div>
  )
}
