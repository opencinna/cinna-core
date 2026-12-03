import { ArrowRight, TriangleAlert } from "lucide-react"
import type { ReactNode } from "react"

import type { AgentEnvActionLogPublic } from "@/client"
import { RelativeTime } from "@/components/Common/RelativeTime"
import { StatusDot } from "@/components/Common/StatusDot"
import { Badge } from "@/components/ui/badge"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { cn } from "@/lib/utils"
import {
  actionLabel,
  actorDisplay,
  actorTypeLabel,
  formatDuration,
  shortId,
  statusLabel,
  statusTone,
  triggerLabel,
} from "./envAuditLabels"
import { useCopyText } from "./useCopyText"

/** Which consumer is reading — the owner sees no Owner fact and no batch. */
export type OperationScope = { env?: string; batch?: string }

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex items-baseline justify-between gap-3">
      <dt className="shrink-0 text-xs text-muted-foreground">{label}</dt>
      <dd className="min-w-0 truncate text-right text-sm">{children}</dd>
    </div>
  )
}

/** A visible value that exists to be pasted, as its own copy control. */
function CopyValue({
  value,
  display,
  what,
}: {
  value: string
  display: string
  what: string
}) {
  const copy = useCopyText()
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button
          type="button"
          className="max-w-full cursor-pointer truncate rounded font-mono text-xs hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
          aria-label={`Copy the ${what.toLowerCase()}`}
          onClick={() => void copy(value, what)}
        >
          {display}
        </button>
      </TooltipTrigger>
      <TooltipContent side="top" className="max-w-sm text-xs">
        {display !== value && <p className="font-mono break-all">{value}</p>}
        <p>Click to copy</p>
      </TooltipContent>
    </Tooltip>
  )
}

const LINK_BUTTON =
  "max-w-full truncate rounded text-sm hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"

function finishedValue(log: AgentEnvActionLogPublic): ReactNode {
  if (log.status === "in_progress") return "Still running"
  if (log.status === "interrupted" && !log.finished_at) return "Interrupted"
  if (!log.finished_at) return null
  return <RelativeTime timestamp={log.finished_at} showTooltip />
}

interface OperationFactListProps {
  log: AgentEnvActionLogPublic
  showOwner: boolean
  /** Admin only: narrow the Logs list to this env / batch (closes the dialog). */
  onScopeTo?: (scope: OperationScope) => void
}

export function OperationFactList({
  log,
  showOwner,
  onScopeTo,
}: OperationFactListProps) {
  const envName = [log.agent_name, log.instance_name]
    .filter(Boolean)
    .join(" · ")
  const duration = formatDuration(log.duration_ms)
  const finished = finishedValue(log)
  const actor = actorDisplay(log.actor_type, log.actor_label)
  const actorType = actorTypeLabel(log.actor_type)

  return (
    <dl className="space-y-1.5">
      <Fact label="Status">
        <StatusDot
          tone={statusTone(log.status)}
          label={statusLabel(log.status)}
          className="ml-auto"
        />
      </Fact>
      <Fact label="Action">{actionLabel(log.action)}</Fact>
      {envName && (
        <Fact label="Environment">
          {onScopeTo && log.environment_id ? (
            <button
              type="button"
              className={LINK_BUTTON}
              onClick={() =>
                onScopeTo({ env: log.environment_id ?? undefined })
              }
            >
              {envName}
            </button>
          ) : (
            envName
          )}
        </Fact>
      )}
      {showOwner && log.owner_email && (
        <Fact label="Owner">{log.owner_email}</Fact>
      )}
      <Fact label="Trigger">{triggerLabel(log.trigger)}</Fact>
      <Fact label="Actor">
        {actor === actorType ? actorType : `${actorType} · ${actor}`}
      </Fact>
      {log.started_at && (
        <Fact label="Started">
          <RelativeTime timestamp={log.started_at} showTooltip />
        </Fact>
      )}
      {finished && <Fact label="Finished">{finished}</Fact>}
      {duration && <Fact label="Duration">{duration}</Fact>}
      {log.env_template && <Fact label="Template">{log.env_template}</Fact>}
      {onScopeTo && log.batch_id && (
        <Fact label="Batch">
          <button
            type="button"
            className={cn(LINK_BUTTON, "font-mono text-xs")}
            onClick={() => onScopeTo({ batch: log.batch_id ?? undefined })}
          >
            {shortId(log.batch_id)}
          </button>
        </Fact>
      )}
      <Fact label="Operation">
        <CopyValue
          value={log.operation_id}
          display={shortId(log.operation_id)}
          what="Operation id"
        />
      </Fact>
    </dl>
  )
}

// ── Versions ────────────────────────────────────────────────────────────────

const VERSION_ROWS: Array<{ key: string; label: string }> = [
  { key: "image_tag", label: "Image tag" },
  { key: "image_version", label: "Image" },
  { key: "env_version", label: "Environment" },
  { key: "env_core", label: "Env core" },
  { key: "env_core_hash", label: "Env core hash" },
  { key: "opencode", label: "OpenCode" },
  { key: "claude_code", label: "Claude Code" },
  { key: "claude_agent_sdk", label: "Claude Agent SDK" },
]

function versionValue(
  snapshot: Record<string, unknown> | null | undefined,
  key: string,
): string | null {
  const value = snapshot?.[key]
  if (value === null || value === undefined) return null
  const text = String(value)
  return text || null
}

/** The short form of an image tag (`repo:abcdef…` → its hash, 12 chars). */
function shortTag(tag: string): string {
  const parts = tag.split(":")
  return (parts.length > 1 ? parts[parts.length - 1] || tag : tag).slice(0, 12)
}

function VersionValue({
  value,
  rowKey,
  emphasise,
}: {
  value: string | null
  rowKey: string
  emphasise: boolean
}) {
  if (!value) return <span className="text-xs text-muted-foreground">—</span>
  if (rowKey === "image_tag") {
    return (
      <CopyValue value={value} display={shortTag(value)} what="Image tag" />
    )
  }
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span
          className={cn(
            "block cursor-default truncate font-mono text-xs",
            emphasise && "font-medium text-foreground",
          )}
        >
          {value}
        </span>
      </TooltipTrigger>
      <TooltipContent
        side="top"
        className="max-w-sm font-mono text-xs break-all"
      >
        {value}
      </TooltipContent>
    </Tooltip>
  )
}

export function OperationVersions({ log }: { log: AgentEnvActionLogPublic }) {
  const before = log.versions_before
  const after = log.versions_after
  const drift = log.meta?.core_version_drift === true
  const rows = VERSION_ROWS.map((row) => ({
    ...row,
    before: versionValue(before, row.key),
    after: versionValue(after, row.key),
  })).filter((row) => row.before || row.after)

  return (
    <section className="space-y-2">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-sm font-medium">Versions</h3>
        {drift && (
          <Badge
            variant="outline"
            className="h-5 border-warning/50 text-warning"
          >
            <TriangleAlert />
            Core changed without version bump
          </Badge>
        )}
      </div>
      {rows.length === 0 ? (
        <p className="text-sm text-muted-foreground">No versions recorded.</p>
      ) : (
        <div className="grid grid-cols-[minmax(0,9rem)_minmax(0,1fr)_1rem_minmax(0,1fr)] items-center gap-x-2 gap-y-1">
          <span className="text-xs text-muted-foreground">Component</span>
          <span className="text-xs text-muted-foreground">Before</span>
          <span aria-hidden />
          <span className="text-xs text-muted-foreground">After</span>
          {rows.map((row) => {
            const changed = row.before !== row.after
            return (
              <div
                key={row.key}
                className={cn(
                  "contents",
                  !changed && "[&>*]:text-muted-foreground",
                )}
              >
                <span className="truncate text-xs">{row.label}</span>
                <span className="min-w-0">
                  <VersionValue
                    value={row.before}
                    rowKey={row.key}
                    emphasise={false}
                  />
                </span>
                <span className="flex justify-center">
                  {changed && (
                    <>
                      <ArrowRight className="h-3 w-3 text-muted-foreground" />
                      <span className="sr-only">changed to</span>
                    </>
                  )}
                </span>
                <span className="min-w-0">
                  <VersionValue
                    value={row.after}
                    rowKey={row.key}
                    emphasise={changed}
                  />
                </span>
              </div>
            )
          })}
        </div>
      )}
    </section>
  )
}

// ── Request details (`meta`) ────────────────────────────────────────────────

const META_FACTS: Array<{ key: string; label: string; mono?: boolean }> = [
  { key: "exit_code", label: "Exit code" },
  { key: "command", label: "Command", mono: true },
  { key: "lines", label: "Lines" },
  { key: "tail", label: "Tail" },
  { key: "source_ip", label: "Source IP" },
  { key: "exit_reason", label: "Exit reason" },
]

function metaText(value: unknown): string | null {
  if (value === null || value === undefined || value === "") return null
  if (typeof value === "string" || typeof value === "number") {
    return String(value)
  }
  if (typeof value === "boolean") return value ? "Yes" : "No"
  return null
}

export function OperationRequestDetails({
  log,
}: {
  log: AgentEnvActionLogPublic
}) {
  const seen = new Set<string>()
  const facts = META_FACTS.flatMap((fact) => {
    const text = metaText(log.meta?.[fact.key])
    if (!text || seen.has(fact.label)) return []
    seen.add(fact.label)
    // `lines` / `tail` are counts; the value carries its unit.
    const value =
      fact.key === "lines" || fact.key === "tail" ? `${text} lines` : text
    return [{ ...fact, value }]
  })
  if (facts.length === 0) return null

  return (
    <section className="space-y-2">
      <h3 className="text-sm font-medium">Request details</h3>
      <dl className="space-y-1.5">
        {facts.map((fact) => (
          <div
            key={fact.key}
            className="flex items-baseline justify-between gap-3"
          >
            <dt className="shrink-0 text-xs text-muted-foreground">
              {fact.label}
            </dt>
            <dd
              className={cn(
                "min-w-0 text-right text-sm",
                fact.mono ? "font-mono text-xs break-all" : "break-words",
              )}
            >
              {fact.value}
            </dd>
          </div>
        ))}
      </dl>
    </section>
  )
}
