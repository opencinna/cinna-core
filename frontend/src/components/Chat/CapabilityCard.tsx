import { Link } from "@tanstack/react-router"
import {
  AlertTriangle,
  Ban,
  CheckCircle2,
  CircleSlash,
  Undo2,
  XCircle,
  Zap,
} from "lucide-react"
import { type ReactNode, useEffect, useRef, useState } from "react"

import type { CapabilityProposalPublic } from "@/client"
import { LoadingButton } from "@/components/ui/loading-button"
import {
  ACTION_LABEL,
  ACTION_PENDING_LABEL,
  agentSubKind,
  type CardVariant,
  cardVariant,
  failedSentence,
  primaryAction,
  refusalSentence,
  skippedSigninCount,
  VARIANT_LABEL,
  VARIANT_TITLE,
} from "@/utils/capabilities"
import { CapabilityAgentReadyLine } from "./CapabilityAgentReadyLine"
import {
  CapabilityCardDetails,
  CapabilityCardHeader,
} from "./CapabilityCardDetails"
import { CARD_CLASS, StatusLine } from "./CapabilityCardParts"
import { CapabilityGenericCard } from "./CapabilityGenericCard"
import { CapabilityInstallButton } from "./CapabilityInstallButton"
import { CapabilityProgress } from "./CapabilityProgress"
import { CapabilitySigninList } from "./CapabilitySignin"
import {
  type ProposalAction,
  pendingLabel,
  useCapabilityProposalActions,
} from "./useCapabilityProposalActions"

/** Final states render one line until the user asks for the details. */
const COLLAPSED_STATES = new Set(["ready", "dismissed", "undone", "refused"])

function StateBlock({
  proposal,
  variant,
  itemChanged,
  onSigninClosed,
}: {
  proposal: CapabilityProposalPublic
  variant: Exclude<CardVariant, "generic">
  itemChanged: boolean
  onSigninClosed: () => void
}) {
  const sourceName = proposal.item?.source.name || "this source"
  const provenance = proposal.auto && proposal.state !== "refused" && (
    <StatusLine icon={<Zap className="h-3.5 w-3.5 text-muted-foreground" />}>
      Installed automatically because you trust {sourceName} ·{" "}
      <Link
        to="/settings"
        hash="security"
        className="text-primary hover:underline"
      >
        Auto-install sources
      </Link>
    </StatusLine>
  )

  let body: ReactNode = null
  switch (proposal.state) {
    case "proposed":
      if (itemChanged) {
        body = (
          <StatusLine
            icon={<AlertTriangle className="h-3.5 w-3.5 text-warning" />}
          >
            This addon changed since it was proposed. Check it again before
            installing.
          </StatusLine>
        )
      }
      break
    case "installing":
      body = <CapabilityProgress steps={proposal.progress ?? []} />
      break
    case "needs_signin":
      body = (
        <CapabilitySigninList
          agentId={proposal.agent_id}
          signin={proposal.signin ?? []}
          onAuthorized={onSigninClosed}
        />
      )
      break
    case "ready": {
      if (variant === "knowledge") {
        body = (
          <StatusLine
            icon={<CheckCircle2 className="h-3.5 w-3.5 text-success" />}
          >
            Shared with the agent
          </StatusLine>
        )
        break
      }
      if (variant === "agent") {
        body = <CapabilityAgentReadyLine proposal={proposal} />
        break
      }
      const skipped = skippedSigninCount(proposal)
      body = (
        <StatusLine
          icon={<CheckCircle2 className="h-3.5 w-3.5 text-success" />}
        >
          Installed
          {skipped > 0 && (
            <span className="text-warning">
              {" "}
              · {skipped} {skipped === 1 ? "sign-in" : "sign-ins"} skipped
            </span>
          )}
        </StatusLine>
      )
      break
    }
    case "dismissed":
      body = (
        <StatusLine
          icon={<CircleSlash className="h-3.5 w-3.5 text-muted-foreground" />}
        >
          Dismissed
        </StatusLine>
      )
      break
    case "undone":
      body = (
        <StatusLine
          icon={<Undo2 className="h-3.5 w-3.5 text-muted-foreground" />}
        >
          Removed — it had been installed automatically
        </StatusLine>
      )
      break
    case "failed":
      body = (
        <StatusLine icon={<XCircle className="h-3.5 w-3.5 text-destructive" />}>
          {variant !== "addon"
            ? failedSentence(proposal)
            : proposal.error?.code === "interrupted"
              ? "The install was interrupted."
              : proposal.error?.message || "The install failed."}
        </StatusLine>
      )
      break
    case "refused":
      body = (
        <StatusLine
          icon={<Ban className="h-3.5 w-3.5 text-muted-foreground" />}
        >
          {refusalSentence(
            proposal.refusal?.code,
            proposal.item?.kind || proposal.kind,
            agentSubKind(proposal),
          )}
        </StatusLine>
      )
      break
  }
  if (!provenance && !body) return null
  return (
    <div className="space-y-1.5">
      {provenance}
      {body}
    </div>
  )
}

/**
 * S1 — a building agent's proposal, in the message that made it: the
 * server's facts, the agent's words in their labelled boxes, and the one or
 * two writes the current state allows. Which card renders is read from the
 * proposal record (`kind`, `item.agent.sub_kind`, `actions`); the tool input
 * is used only to find it.
 */
export function CapabilityCard({
  proposal,
}: {
  proposal: CapabilityProposalPublic
}) {
  const variant = cardVariant(proposal)
  if (variant === "generic")
    return <CapabilityGenericCard proposal={proposal} />
  return <KnownCapabilityCard proposal={proposal} variant={variant} />
}

function KnownCapabilityCard({
  proposal,
  variant,
}: {
  proposal: CapabilityProposalPublic
  variant: Exclude<CardVariant, "generic">
}) {
  const containerRef = useRef<HTMLDivElement>(null)
  const [itemChanged, setItemChanged] = useState(false)
  const [expanded, setExpanded] = useState(false)
  const actions = useCapabilityProposalActions(proposal, {
    onItemChanged: () => setItemChanged(true),
  })
  const pending = actions.isPending ? actions.variables : undefined
  const busy = actions.isPending

  const act = (action: ProposalAction) => {
    if (action.kind === "act") setItemChanged(false)
    actions.mutate(action)
  }

  // A state change can unmount the button that had focus (Install → the step
  // list); focus goes to the card rather than to the page (R21).
  const lastState = useRef(proposal.state)
  useEffect(() => {
    if (lastState.current === proposal.state) return
    lastState.current = proposal.state
    if (document.activeElement === document.body) containerRef.current?.focus()
  }, [proposal.state])

  const collapsible = COLLAPSED_STATES.has(proposal.state)
  const showDetails = !collapsible || expanded
  const title = proposal.item?.title || VARIANT_TITLE[variant]
  const primary = primaryAction(proposal)

  const button = (
    action: Exclude<ProposalAction, { kind: "act" }>,
    label: string,
    tone: "ghost" | "outline",
  ) => {
    const loading = pending?.kind === action.kind
    return (
      <LoadingButton
        size="sm"
        variant={tone}
        loading={loading}
        disabled={busy}
        onClick={() => act(action)}
      >
        {loading ? pendingLabel(action) : label}
      </LoadingButton>
    )
  }

  let actionRow: ReactNode = null
  if (proposal.state === "proposed") {
    actionRow = (
      <>
        {primary && (
          <CapabilityInstallButton
            canRememberSource={!!proposal.can_remember_source}
            sourceName={proposal.item?.source.name || "this source"}
            disabled={busy}
            loading={pending?.kind === "act"}
            label={ACTION_LABEL[primary]}
            pendingLabel={ACTION_PENDING_LABEL[primary]}
            onInstall={(remember) =>
              act({ kind: "act", action: primary, remember })
            }
          />
        )}
        {button({ kind: "dismiss" }, "Dismiss", "ghost")}
      </>
    )
  } else if (proposal.state === "needs_signin") {
    actionRow = button({ kind: "skipSignin" }, "Skip sign-in", "outline")
  } else if (proposal.state === "failed") {
    actionRow = button({ kind: "retry" }, "Retry", "outline")
  } else if (proposal.state === "ready" && proposal.can_undo) {
    actionRow = button({ kind: "undo" }, "Undo", "outline")
  }

  return (
    // biome-ignore lint/a11y/useSemanticElements: a chat card, not a form; a fieldset would bring form semantics and its own border and layout quirks.
    <div
      ref={containerRef}
      role="group"
      aria-label={`${VARIANT_LABEL[variant]}: ${title}`}
      tabIndex={-1}
      className={`${CARD_CLASS} outline-none focus-visible:ring-2 focus-visible:ring-ring`}
    >
      <CapabilityCardHeader
        proposal={proposal}
        variant={variant}
        expanded={collapsible ? expanded : undefined}
        onToggle={collapsible ? () => setExpanded((v) => !v) : undefined}
      />
      {showDetails && <CapabilityCardDetails proposal={proposal} />}
      <StateBlock
        proposal={proposal}
        variant={variant}
        itemChanged={itemChanged}
        onSigninClosed={() => {
          if (!busy) actions.mutate({ kind: "refresh" })
        }}
      />
      {actionRow && (
        <div className="flex flex-wrap items-center gap-2">{actionRow}</div>
      )}
    </div>
  )
}
