import { AlertTriangle } from "lucide-react"
import type { AdminAgentEnvironmentPublic } from "@/client"
import {
  formatRelativeTimestamp,
  RelativeTime,
} from "@/components/Common/RelativeTime"
import { StatusDot } from "@/components/Common/StatusDot"
import { Badge } from "@/components/ui/badge"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import useCustomToast from "@/hooks/useCustomToast"
import { revisionLabel } from "@/utils/bundleRevision"

/**
 * Cell renderers for the admin environments table (`AdminEnvTable`), split
 * out so the table file holds the column list and the table, not the shapes.
 */

// ---------------------------------------------------------------------------
// Status badge helpers
// ---------------------------------------------------------------------------

export const TRANSITIONAL_STATUSES = new Set([
  "creating",
  "building",
  "initializing",
  "starting",
  "rebuilding",
  "activating",
])

export function StatusBadge({ status }: { status: string }) {
  const colors: Record<string, string> = {
    running:
      "bg-emerald-100 text-emerald-800 dark:bg-emerald-900 dark:text-emerald-200",
    stopped:
      "bg-neutral-100 text-neutral-700 dark:bg-neutral-800 dark:text-neutral-300",
    suspended:
      "bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-300",
    error: "bg-red-100 text-red-800 dark:bg-red-900 dark:text-red-200",
    deprecated: "bg-muted text-muted-foreground",
  }
  const amber =
    "bg-amber-100 text-amber-800 dark:bg-amber-900 dark:text-amber-200"
  const cls = TRANSITIONAL_STATUSES.has(status)
    ? amber
    : (colors[status] ?? amber)

  return (
    <span
      className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-xs font-medium ${cls}`}
    >
      {TRANSITIONAL_STATUSES.has(status) && (
        <span className="relative flex h-2 w-2">
          <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-amber-400 opacity-75" />
          <span className="relative inline-flex rounded-full h-2 w-2 bg-amber-500" />
        </span>
      )}
      {status}
    </span>
  )
}

export function StaleBadge({
  isStale,
  currentTag,
  expectedTag,
}: {
  isStale: boolean
  currentTag: string | null
  expectedTag: string | null
}) {
  if (!isStale) return null
  // `||`: an empty tag from the wire reads as absent, not as a blank.
  const shortCurrent = currentTag?.split(":").pop()?.slice(0, 12) || "none"
  const shortExpected = expectedTag?.split(":").pop()?.slice(0, 12) || "unknown"
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span className="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-xs font-medium bg-orange-100 text-orange-800 dark:bg-orange-900 dark:text-orange-200 cursor-default">
          Stale
        </span>
      </TooltipTrigger>
      <TooltipContent>
        <p className="font-mono text-xs">current: {shortCurrent}</p>
        <p className="font-mono text-xs">expected: {shortExpected}</p>
      </TooltipContent>
    </Tooltip>
  )
}

export function ModelHealthCell({ warning }: { warning: boolean }) {
  if (!warning) return <span className="text-xs text-muted-foreground">OK</span>
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span className="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-xs font-medium bg-orange-100 text-orange-800 dark:bg-orange-900 dark:text-orange-200 cursor-default">
          <AlertTriangle className="h-3 w-3" />
          Model
        </span>
      </TooltipTrigger>
      <TooltipContent>
        <p className="text-xs">
          A configured AI model is deprecated or unavailable. Owner should
          reconfigure / restart this environment.
        </p>
      </TooltipContent>
    </Tooltip>
  )
}

/**
 * Bundle provenance for one env row.
 *
 * Three shapes:
 *  - non-bundle agent (``bundle_id`` null) → em dash
 *  - publisher install → bundle ID only, never an update badge (a publisher is
 *    the source of the revision, so it can't be "behind" it)
 *  - consumer install → bundle ID + installed revision, plus an amber
 *    ``→ v1.5`` badge when a newer bundle revision exists
 *
 * Deliberately amber and arrow-shaped rather than reusing the orange "Stale"
 * badge: bundle revision drift and container image staleness are different
 * axes (apply-update vs. rebuild) and must not read as the same problem.
 */
export function BundleCell({ env }: { env: AdminAgentEnvironmentPublic }) {
  if (!env.bundle_id) {
    return <span className="text-muted-foreground text-xs">—</span>
  }

  // Publisher rows are bundle ID only: a publisher *is* the source of the
  // revision, so neither "installed at" nor "behind" means anything there.
  const installedLabel = env.is_publisher_install
    ? null
    : revisionLabel(
        env.installed_revision_version,
        env.installed_revision_number,
      )
  const latestLabel = revisionLabel(
    env.latest_revision_version,
    env.latest_revision_number,
  )
  const showUpdate = !!env.update_available && !env.is_publisher_install

  return (
    <div className="space-y-0.5">
      <Tooltip>
        <TooltipTrigger asChild>
          <p className="font-mono text-xs truncate max-w-[160px] cursor-default">
            {env.bundle_id}
          </p>
        </TooltipTrigger>
        <TooltipContent>
          <p className="font-mono text-xs">{env.bundle_id}</p>
          {env.is_publisher_install && (
            <p className="text-xs">Publisher install</p>
          )}
          {!env.is_publisher_install && env.update_mode && (
            <p className="text-xs">Update mode: {env.update_mode}</p>
          )}
        </TooltipContent>
      </Tooltip>
      {(installedLabel || (showUpdate && latestLabel)) && (
        <div className="flex items-center gap-1">
          {installedLabel && (
            <Badge
              variant="outline"
              className="text-[10px] font-mono px-1 py-0"
            >
              {installedLabel}
            </Badge>
          )}
          {showUpdate && latestLabel && (
            <Tooltip>
              <TooltipTrigger asChild>
                <span className="inline-flex items-center rounded-full px-1.5 py-0.5 text-[10px] font-medium font-mono bg-amber-100 text-amber-800 dark:bg-amber-900 dark:text-amber-200 cursor-default">
                  → {latestLabel}
                </span>
              </TooltipTrigger>
              <TooltipContent>
                <p className="text-xs">
                  A newer bundle revision has been published. Resolved by
                  applying the update, not by rebuilding the image.
                </p>
              </TooltipContent>
            </Tooltip>
          )}
        </div>
      )}
    </div>
  )
}

export function InUseBadge({
  inUse,
  count,
}: {
  inUse: boolean
  count: number
}) {
  if (!inUse) return <span className="text-xs text-muted-foreground">No</span>
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span className="inline-flex items-center gap-1 text-xs font-medium text-blue-700 dark:text-blue-300 cursor-default">
          <span className="relative flex h-2 w-2">
            <span className="animate-pulse absolute inline-flex h-full w-full rounded-full bg-blue-400 opacity-75" />
            <span className="relative inline-flex rounded-full h-2 w-2 bg-blue-500" />
          </span>
          In use
        </span>
      </TooltipTrigger>
      <TooltipContent>
        <p className="text-xs">
          {count} active session{count !== 1 ? "s" : ""}
        </p>
      </TooltipContent>
    </Tooltip>
  )
}

/**
 * The image tag's short hash as its own copy control (§2 Copying a visible
 * value): the full tag is in the tooltip and on the clipboard.
 */
export function ImageTagCell({ tag }: { tag: string | null }) {
  const { showSuccessToast, showErrorToast } = useCustomToast()
  if (!tag) return <span className="text-muted-foreground text-xs">—</span>
  const tagParts = tag.split(":")
  const shortHash = (
    tagParts.length > 1 ? (tagParts[tagParts.length - 1] ?? tag) : tag
  ).slice(0, 12)

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(tag)
      showSuccessToast("Image tag copied")
    } catch {
      // `navigator.clipboard` is undefined outside a secure context.
      showErrorToast("Failed to copy the image tag")
    }
  }

  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button
          type="button"
          className="cursor-pointer rounded font-mono text-xs hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
          aria-label="Copy the image tag"
          onClick={() => void copy()}
        >
          {shortHash}
        </button>
      </TooltipTrigger>
      <TooltipContent side="top">
        <p className="font-mono text-xs">{tag}</p>
        <p className="text-xs">Click to copy</p>
      </TooltipContent>
    </Tooltip>
  )
}

/** A wire timestamp as a relative label, full date on hover. */
export function DateCell({ date }: { date: string | null }) {
  if (!date) return <span className="text-muted-foreground text-xs">—</span>
  return (
    <RelativeTime
      timestamp={date}
      fallback="—"
      showTooltip
      className="text-xs cursor-default whitespace-nowrap"
    />
  )
}

interface VersionCellProps {
  /** What the environment really runs, as last read from its manifest. */
  live: string | null | undefined
  /** What its template's Dockerfile pins. */
  expected: string | null | undefined
  /** When the manifest was read (`runtime_manifest_at`). */
  readAt: string | null | undefined
  /** Where the versions came from (`runtime_manifest_source`); null with versions present means live. */
  source?: string | null
  /** A trailing fact for the reason line (the Agent SDK beside Claude Code). */
  extra?: string | null
}

/**
 * One "live value vs expected" cell: a `StatusDot` whose label is the version
 * the environment runs — `on` when it matches the template, `warning` when it
 * differs, `off` / "unknown" when it was never read. The expected value and
 * the read time are the reason (tooltip + `sr-only`), not a second column.
 */
export function VersionCell({
  live,
  expected,
  readAt,
  source,
  extra,
}: VersionCellProps) {
  // `||`, not `??`: an empty string from the wire is as unknown as a null.
  const liveValue = live || null
  const expectedValue = expected || null
  const readLabel = readAt ? formatRelativeTimestamp(readAt) : null

  const parts: string[] = []
  if (!liveValue) {
    parts.push(
      "No version recorded yet — recorded on the next start or rebuild",
    )
    if (expectedValue) parts.push(`expected ${expectedValue}`)
  } else if (source === "image") {
    parts.push(
      `Expected ${expectedValue || "unknown"} · from the image, not started since rebuild`,
    )
  } else {
    parts.push(`Expected ${expectedValue || "unknown"}`)
    if (readLabel) parts.push(`read ${readLabel}`)
  }
  if (extra) parts.push(extra)

  const tone = !liveValue
    ? "off"
    : liveValue === expectedValue
      ? "on"
      : "warning"

  return (
    <StatusDot
      tone={tone}
      label={liveValue || "unknown"}
      reason={parts.join(" · ")}
      className="whitespace-nowrap"
    />
  )
}
