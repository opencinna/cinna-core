import { PackageSearch } from "lucide-react"

import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import { Skeleton } from "@/components/ui/skeleton"
import { CapabilityCard } from "./CapabilityCard"
import { CARD_CLASS } from "./CapabilityCardParts"
import {
  useMatchedCapabilityProposal,
  useRecheckWhenUnmatched,
} from "./CapabilityProposalsProvider"

interface CapabilityProposalBlockProps {
  /** The agent message holding the tool event; unknown while it streams. */
  messageId?: string
  /** This event's position among the message's proposals of the same `ref`. */
  occurrence: number
  /** Used for matching only — nothing from the tool input is rendered. */
  toolInput?: Record<string, unknown>
  /** The message is still streaming: no match yet means "not yet". */
  isLive: boolean
}

/**
 * The `capabilities_propose` tool event: finds its proposal and renders the
 * card, or the state of the search for it. Same in compact and detailed
 * modes — it is a decision surface, not trace.
 */
export function CapabilityProposalBlock({
  messageId,
  occurrence,
  toolInput,
  isLive,
}: CapabilityProposalBlockProps) {
  const ref = typeof toolInput?.ref === "string" ? toolInput.ref : undefined
  const reason =
    typeof toolInput?.reason === "string" ? toolInput.reason : undefined
  const match = useMatchedCapabilityProposal({
    messageId,
    occurrence,
    ref,
    reason,
  })

  useRecheckWhenUnmatched(match.status === "unmatched" && !isLive)

  if (match.status === "matched") {
    return <CapabilityCard proposal={match.proposal} />
  }
  if (match.status === "error") {
    return (
      <div className={CARD_CLASS}>
        <QueryErrorAlert
          compact
          error={match.error}
          fallback="Couldn't load this proposal"
          onRetry={match.refetch}
        />
      </div>
    )
  }
  if (match.status === "loading" || (match.status === "unmatched" && isLive)) {
    return (
      <div className={CARD_CLASS} aria-busy="true">
        <Skeleton className="h-4 w-40" />
        <Skeleton className="h-3 w-64" />
      </div>
    )
  }
  // Unmatched once settled, or a viewer with no proposals to act on. The
  // generic tool block is not a fallback: it renders tool-input strings as
  // markdown, and the agent's `reason` must never read as rich text.
  return (
    <div
      className={`${CARD_CLASS} flex items-center gap-2 space-y-0 text-muted-foreground`}
    >
      <PackageSearch className="h-4 w-4 shrink-0" />
      <span className="font-medium text-foreground">Proposal</span>
      {match.status === "unmatched" && (
        <span className="min-w-0 truncate">
          Not recorded — there is nothing to act on.
        </span>
      )}
    </div>
  )
}
