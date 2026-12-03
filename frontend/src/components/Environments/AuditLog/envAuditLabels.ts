import type { RowStatusTone } from "@/components/Common/ListRow"

/**
 * Human labels for the environment audit log's vocabulary — actions,
 * triggers, actor types, statuses and output sources — shared by the admin
 * Logs tab, the operation details dialog and the owner's environment history,
 * so one operation reads the same to an admin and to its owner.
 *
 * The maps are keyed by the backend catalog codes
 * (`services/environments/env_audit/catalog.py`). A code missing here falls
 * back to the code humanised (`cron_skipped` → "Cron skipped"), so a code
 * added on the server never renders blank.
 */

/** `cron_skipped` → "Cron skipped". */
export function humanizeCode(code: string): string {
  const words = code.replace(/[_-]+/g, " ").trim()
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : code
}

const ACTION_LABELS: Record<string, string> = {
  // Lifecycle
  create: "Create",
  start: "Start",
  stop: "Stop",
  suspend: "Suspend",
  wake: "Wake",
  restart: "Restart",
  rebuild: "Rebuild",
  delete: "Delete",
  discard: "Discard build",
  // Steps
  setup_after_rebuild: "Setup after rebuild",
  package_install: "Package install",
  system_package_install: "System packages",
  workspace_setup_script: "Setup script",
  workspace_setup: "Workspace setup",
  credential_sync: "Credential sync",
  file_sync: "File sync",
  provisioning: "Provisioning",
  cron_skipped: "Schedule skipped",
  // Reads
  terminal_session: "Terminal session",
  logs_follow: "Follow logs",
  logs_snapshot: "Logs snapshot",
  cli_exec: "CLI command",
  run_command: "Run command",
}

/** Trigger labels are nouns of origin: where the operation came from. */
const TRIGGER_LABELS: Record<string, string> = {
  owner_ui: "App",
  admin_ui: "Admin page",
  admin_rebuild: "Admin rebuild",
  admin_bulk_rebuild: "Bulk rebuild",
  agent_create: "Agent creation",
  env_switch: "Environment switch",
  env_reconfigure: "Reconfiguration",
  agent_delete: "Agent deletion",
  user_cleanup: "User cleanup",
  build_discard: "Build discard",
  bundle_install: "Bundle install",
  bundle_update: "Bundle update",
  bundle_auto_update: "Bundle auto-update",
  bundle_git_apply: "Bundle git apply",
  plugin_sync: "Plugin sync",
  ai_credential_change: "AI key change",
  session_autowake: "Session wake",
  usage_intent: "Usage wake",
  agent_api_wake: "Agent API",
  webapp_wake: "Web app",
  status_refresh: "Status refresh",
  cron_run: "Schedule",
  cron_skipped: "Skipped schedule",
  webhook: "Webhook",
  suspension_idle: "Idle suspension",
  cli_sync_idle: "CLI idle",
  cli_wake: "CLI wake",
  cli_restart: "CLI restart",
  cli_rebuild: "CLI rebuild",
  cli_exec: "CLI command",
  chat_command: "Chat command",
  console: "Console",
  unknown: "Unknown",
}

const ACTOR_TYPE_LABELS: Record<string, string> = {
  user: "Owner",
  admin: "Admin",
  system: "System",
  scheduler: "Scheduler",
  cli: "CLI",
  agent: "Agent",
  external: "External",
  unknown: "Unknown",
}

const STATUS_LABELS: Record<string, string> = {
  success: "Succeeded",
  error: "Failed",
  skipped: "Skipped",
  in_progress: "Running",
  interrupted: "Interrupted",
}

const STATUS_TONES: Record<string, RowStatusTone> = {
  success: "on",
  error: "error",
  interrupted: "warning",
  skipped: "off",
  // `RowStatusTone` has no "in progress" tone; the neutral dot is the closest.
  in_progress: "off",
}

const OUTPUT_SOURCE_LABELS: Record<string, string> = {
  window: "During operation",
  pre_removal_tail: "Before removal",
}

export const actionLabel = (code: string): string =>
  ACTION_LABELS[code] || humanizeCode(code)

export const triggerLabel = (code: string | null | undefined): string =>
  (code && TRIGGER_LABELS[code]) || humanizeCode(code || "unknown")

export const actorTypeLabel = (code: string | null | undefined): string =>
  (code && ACTOR_TYPE_LABELS[code]) || humanizeCode(code || "unknown")

export const statusLabel = (code: string): string =>
  STATUS_LABELS[code] || humanizeCode(code)

export const statusTone = (code: string): RowStatusTone =>
  STATUS_TONES[code] || "off"

export const outputSourceLabel = (code: string): string =>
  OUTPUT_SOURCE_LABELS[code] || humanizeCode(code)

/** Actor types whose `actor_label` is a person or a CLI token's owner. */
const LABELLED_ACTORS = new Set(["user", "admin", "cli"])

/**
 * Who did it, in one phrase: the person's label for user/admin/cli rows, the
 * actor type ("Scheduler", "System") otherwise.
 */
export function actorDisplay(
  actorType: string | null | undefined,
  actorLabel: string | null | undefined,
): string {
  if (actorType && LABELLED_ACTORS.has(actorType) && actorLabel) {
    return actorLabel
  }
  return actorTypeLabel(actorType)
}

/** The shared glyph tooltips, so admin and owner lists read the same. */
export const OUTPUT_FLAG_LABEL = "Container output captured"
export const READ_FLAG_LABEL = "Read access"
export const NOISE_TOGGLE_LABEL = "Show routine events"
export const NOISE_TOGGLE_HINT =
  "Automatic starts, stops, suspends and wakes, and read access such as terminal sessions. Errors always show."

/** "850 ms", "12.4 s", "3 min 05 s", "2 h 04 min". */
export function formatDuration(ms: number | null | undefined): string | null {
  if (ms === null || ms === undefined || ms < 0) return null
  if (ms < 1000) return `${Math.round(ms)} ms`
  const seconds = ms / 1000
  if (seconds < 60) return `${seconds.toFixed(1)} s`
  const totalSeconds = Math.round(seconds)
  const minutes = Math.floor(totalSeconds / 60)
  if (minutes < 60) {
    const rest = String(totalSeconds % 60).padStart(2, "0")
    return `${minutes} min ${rest} s`
  }
  const hours = Math.floor(minutes / 60)
  const restMinutes = String(minutes % 60).padStart(2, "0")
  return `${hours} h ${restMinutes} min`
}

/** "512 B", "16 KB", "2.4 MB". */
export function formatBytes(bytes: number | null | undefined): string | null {
  if (bytes === null || bytes === undefined || bytes < 0) return null
  if (bytes < 1024) return `${bytes} B`
  const kb = bytes / 1024
  if (kb < 1024) return `${kb < 10 ? kb.toFixed(1) : Math.round(kb)} KB`
  const mb = kb / 1024
  return `${mb < 10 ? mb.toFixed(1) : Math.round(mb)} MB`
}

/** The first 8 characters of an id — the short form used in chips and facts. */
export const shortId = (id: string): string => id.slice(0, 8)
