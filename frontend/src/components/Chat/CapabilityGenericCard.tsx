import {
  Ban,
  CheckCircle2,
  CircleSlash,
  PackageSearch,
  Undo2,
  XCircle,
} from "lucide-react"
import { type ReactNode, useEffect, useRef } from "react"

import type { CapabilityProposalPublic } from "@/client"
import { LoadingButton } from "@/components/ui/loading-button"
import { refusalSentence, VARIANT_LABEL } from "@/utils/capabilities"
import { CARD_CLASS, StatusLine } from "./CapabilityCardParts"
import { CapabilityProgress } from "./CapabilityProgress"
import { useCapabilityProposalActions } from "./useCapabilityProposalActions"

const noop = () => {}

/**
 * S4 — a proposal this client can't act on (an unknown kind, or only unknown
 * actions, from a newer server). Header and summary only: an unknown kind's
 * text is not vetted here, so there is no reason box. The user can still
 * clear it.
 */
export function CapabilityGenericCard({
  proposal,
}: {
  proposal: CapabilityProposalPublic
}) {
  const dismiss = useCapabilityProposalActions(proposal, {
    onItemChanged: noop,
  })
  const title = proposal.item?.title || "Proposal"

  // Dismiss unmounts its own button; focus lands on the card, not the page.
  const containerRef = useRef<HTMLDivElement>(null)
  const lastState = useRef(proposal.state)
  useEffect(() => {
    if (lastState.current === proposal.state) return
    lastState.current = proposal.state
    if (document.activeElement === document.body) containerRef.current?.focus()
  }, [proposal.state])
  const summary = proposal.item?.summary

  let status: ReactNode = null
  switch (proposal.state) {
    case "installing":
      status = <CapabilityProgress steps={proposal.progress ?? []} />
      break
    case "ready":
      status = (
        <StatusLine
          icon={<CheckCircle2 className="h-3.5 w-3.5 text-success" />}
        >
          Done
        </StatusLine>
      )
      break
    case "undone":
      status = (
        <StatusLine
          icon={<Undo2 className="h-3.5 w-3.5 text-muted-foreground" />}
        >
          Removed — it had been installed automatically
        </StatusLine>
      )
      break
    case "dismissed":
      status = (
        <StatusLine
          icon={<CircleSlash className="h-3.5 w-3.5 text-muted-foreground" />}
        >
          Dismissed
        </StatusLine>
      )
      break
    case "refused":
      status = (
        <StatusLine
          icon={<Ban className="h-3.5 w-3.5 text-muted-foreground" />}
        >
          {refusalSentence(
            proposal.refusal?.code,
            proposal.item?.kind || proposal.kind,
          )}
        </StatusLine>
      )
      break
    case "failed":
      status = (
        <StatusLine icon={<XCircle className="h-3.5 w-3.5 text-destructive" />}>
          {proposal.error?.message || "It failed."}
        </StatusLine>
      )
      break
  }

  return (
    // biome-ignore lint/a11y/useSemanticElements: a chat card, not a form; a fieldset would bring form semantics and its own border and layout quirks.
    <div
      ref={containerRef}
      role="group"
      aria-label={`${VARIANT_LABEL.generic}: ${title}`}
      tabIndex={-1}
      className={`${CARD_CLASS} outline-none focus-visible:ring-2 focus-visible:ring-ring`}
    >
      <div className="flex min-w-0 items-start gap-2">
        <PackageSearch className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />
        <span className="min-w-0 truncate font-medium">{title}</span>
      </div>
      {summary && (
        <p className="line-clamp-2 break-words text-muted-foreground">
          {summary}
        </p>
      )}
      {status}
      {proposal.state === "proposed" && (
        <div className="flex items-center">
          {/* Outline: a lone ghost button reads as indented. */}
          <LoadingButton
            size="sm"
            variant="outline"
            loading={dismiss.isPending}
            disabled={dismiss.isPending}
            onClick={() => dismiss.mutate({ kind: "dismiss" })}
          >
            {dismiss.isPending ? "Dismissing…" : "Dismiss"}
          </LoadingButton>
        </div>
      )}
    </div>
  )
}
