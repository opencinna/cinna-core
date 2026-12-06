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
import { refusalSentence, skippedSigninCount } from "@/utils/capabilities"
import {
  CapabilityCardDetails,
  CapabilityCardHeader,
} from "./CapabilityCardDetails"
import { CapabilityInstallButton } from "./CapabilityInstallButton"
import { CapabilityProgress } from "./CapabilityProgress"
import { CapabilitySigninList } from "./CapabilitySignin"
import {
  PENDING_LABEL,
  type ProposalAction,
  useCapabilityProposalActions,
} from "./useCapabilityProposalActions"

/** Final states render one line until the user asks for the details. */
const COLLAPSED_STATES = new Set(["ready", "dismissed", "undone", "refused"])

export const CARD_CLASS =
  "w-full max-w-2xl space-y-2 rounded-lg border bg-card px-3 py-2.5 text-sm"

function StatusLine({
  icon,
  children,
}: {
  icon: ReactNode
  children: ReactNode
}) {
  return (
    <p className="flex min-w-0 items-start gap-2 text-xs">
      <span className="mt-px flex shrink-0">{icon}</span>
      <span className="min-w-0 break-words">{children}</span>
    </p>
  )
}

function StateBlock({
  proposal,
  itemChanged,
  onSigninClosed,
}: {
  proposal: CapabilityProposalPublic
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
          {proposal.error?.code === "interrupted"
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
          {refusalSentence(proposal.refusal?.code)}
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
 * S1 — a building agent's addon proposal, in the message that made it: the
 * catalog's facts, the agent's reason in its labelled box, and the one or two
 * writes the current state allows. Everything shown comes from the proposal
 * record; the tool input is used only to find it.
 */
export function CapabilityCard({
  proposal,
}: {
  proposal: CapabilityProposalPublic
}) {
  const containerRef = useRef<HTMLDivElement>(null)
  const [itemChanged, setItemChanged] = useState(false)
  const [expanded, setExpanded] = useState(false)
  const actions = useCapabilityProposalActions(proposal, {
    onItemChanged: () => setItemChanged(true),
  })
  const pendingKind = actions.isPending ? actions.variables?.kind : undefined
  const busy = actions.isPending

  const act = (action: ProposalAction) => {
    if (action.kind === "install") setItemChanged(false)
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
  const title = proposal.item?.title || "Addon proposal"

  const button = (
    kind: ProposalAction["kind"],
    label: string,
    variant: "ghost" | "outline",
  ) => (
    <LoadingButton
      size="sm"
      variant={variant}
      loading={pendingKind === kind}
      disabled={busy}
      onClick={() => act({ kind } as ProposalAction)}
    >
      {pendingKind === kind ? PENDING_LABEL[kind] : label}
    </LoadingButton>
  )

  let actionRow: ReactNode = null
  if (proposal.state === "proposed") {
    actionRow = (
      <>
        <CapabilityInstallButton
          canRememberSource={!!proposal.can_remember_source}
          sourceName={proposal.item?.source.name || "this source"}
          disabled={busy}
          loading={pendingKind === "install"}
          onInstall={(remember) => act({ kind: "install", remember })}
        />
        {button("dismiss", "Dismiss", "ghost")}
      </>
    )
  } else if (proposal.state === "needs_signin") {
    actionRow = button("skipSignin", "Skip sign-in", "outline")
  } else if (proposal.state === "failed") {
    actionRow = button("retry", "Retry", "outline")
  } else if (proposal.state === "ready" && proposal.can_undo) {
    actionRow = button("undo", "Undo", "outline")
  }

  return (
    // biome-ignore lint/a11y/useSemanticElements: a chat card, not a form; a fieldset would bring form semantics and its own border and layout quirks.
    <div
      ref={containerRef}
      role="group"
      aria-label={`Addon proposal: ${title}`}
      tabIndex={-1}
      className={`${CARD_CLASS} outline-none focus-visible:ring-2 focus-visible:ring-ring`}
    >
      <CapabilityCardHeader
        proposal={proposal}
        expanded={collapsible ? expanded : undefined}
        onToggle={collapsible ? () => setExpanded((v) => !v) : undefined}
      />
      {showDetails && <CapabilityCardDetails proposal={proposal} />}
      <StateBlock
        proposal={proposal}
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
