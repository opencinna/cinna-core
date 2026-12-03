import { Eye, ScrollText } from "lucide-react"
import type { KeyboardEvent, MouseEvent } from "react"

import type { AgentEnvActionLogPublic } from "@/client"
import { ListRow, RowFlag, RowInfo } from "@/components/Common/ListRow"
import { parseTimestamp, RelativeTime } from "@/components/Common/RelativeTime"
import {
  actionLabel,
  actorDisplay,
  formatDuration,
  OUTPUT_FLAG_LABEL,
  READ_FLAG_LABEL,
  statusLabel,
  statusTone,
  triggerLabel,
} from "./envAuditLabels"

function fullLocalTime(timestamp: string): string | null {
  const date = parseTimestamp(timestamp)
  return date
    ? date.toLocaleString("en-US", {
        month: "short",
        day: "numeric",
        year: "numeric",
        hour: "numeric",
        minute: "2-digit",
      })
    : null
}

interface EnvHistoryRowProps {
  log: AgentEnvActionLogPublic
  /** The reader, so their own operations read "You". */
  currentUserId: string | null
  onOpen: (log: AgentEnvActionLogPublic) => void
}

/**
 * One operation in the owner's environment history. The whole row opens its
 * details (§2 Row as the control); it carries no inline action.
 */
export function EnvHistoryRow({
  log,
  currentUserId,
  onOpen,
}: EnvHistoryRowProps) {
  const actor =
    currentUserId && log.actor_user_id === currentUserId
      ? "You"
      : actorDisplay(log.actor_type, log.actor_label)
  const duration = formatDuration(log.duration_ms)

  const handleClick = (event: MouseEvent<HTMLDivElement>) => {
    const target = event.target
    // Portaled tooltips bubble React events up this tree; a click that did
    // not land inside the row, or landed on a button, is not "open".
    if (!(target instanceof Element)) return
    if (!event.currentTarget.contains(target)) return
    if (target.closest("button")) return
    onOpen(log)
  }

  const handleKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.target !== event.currentTarget) return
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault()
      onOpen(log)
    }
  }

  return (
    // biome-ignore lint/a11y/useSemanticElements: `ListRow` renders divs, which a <button> cannot contain; the row is the Details control.
    <div
      role="button"
      tabIndex={0}
      className="cursor-pointer focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset focus-visible:outline-none"
      onClick={handleClick}
      onKeyDown={handleKeyDown}
    >
      <ListRow
        status={{
          tone: statusTone(log.status),
          label: statusLabel(log.status),
        }}
        title={actionLabel(log.action)}
        meta={
          <>
            <RelativeTime timestamp={log.executed_at} /> · {actor}
          </>
        }
        flags={
          <>
            {log.has_output && (
              <RowFlag icon={ScrollText} label={OUTPUT_FLAG_LABEL} />
            )}
            {log.kind === "read" && (
              <RowFlag icon={Eye} label={READ_FLAG_LABEL} />
            )}
            <RowInfo
              facts={[
                `Triggered by ${triggerLabel(log.trigger)}`,
                duration && `Took ${duration}`,
                fullLocalTime(log.executed_at),
              ]}
            />
          </>
        }
      />
    </div>
  )
}
