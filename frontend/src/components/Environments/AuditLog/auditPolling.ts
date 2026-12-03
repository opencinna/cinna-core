import type { AgentEnvActionLogPublic } from "@/client"
import { parseTimestamp } from "@/components/Common/RelativeTime"

const POLL_MS = 5_000
// Output capture is written after the root finishes; wait this long for it.
const OUTPUT_GRACE_MS = 30_000

// A running row older than this is treated as orphaned (backend crash) and
// no longer polled; the retention sweep marks it interrupted later.
const RUNNING_MAX_AGE_MS = 60 * 60 * 1000

function ageMs(timestamp: string | null | undefined): number | null {
  const parsed = timestamp ? parseTimestamp(timestamp) : null
  return parsed ? Date.now() - parsed.getTime() : null
}

/** Running and not orphaned. */
export function auditRowIsRunning(log: AgentEnvActionLogPublic): boolean {
  if (log.status !== "in_progress") return false
  const age = ageMs(log.started_at || log.executed_at)
  return age === null || age < RUNNING_MAX_AGE_MS
}

/** True while the row can still change: running, or an operation that
 * finished without its output row yet, inside the capture grace window. */
export function auditRowIsSettling(log: AgentEnvActionLogPublic): boolean {
  if (auditRowIsRunning(log)) return true
  if (log.kind !== "operation" || log.has_output !== false) return false
  const sinceFinish = ageMs(log.finished_at)
  return sinceFinish !== null && sinceFinish < OUTPUT_GRACE_MS
}

export function auditPollInterval(
  logs: AgentEnvActionLogPublic[] | undefined,
): number | false {
  return logs?.some(auditRowIsSettling) ? POLL_MS : false
}
