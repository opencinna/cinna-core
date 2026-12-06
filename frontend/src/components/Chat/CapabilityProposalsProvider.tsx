import { useQuery, useQueryClient } from "@tanstack/react-query"
import {
  createContext,
  type ReactNode,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
} from "react"

import {
  CapabilitiesService,
  type CapabilityProposalPublic,
  type CapabilityProposalsPublic,
} from "@/client"
import { useEventSubscription } from "@/hooks/useEventBus"
import { EventTypes } from "@/services/eventService"
import { invalidateAddons } from "@/utils/addons"
import {
  capabilityProposalsQueryKey,
  putCapabilityProposal,
} from "@/utils/capabilities"

interface CapabilityProposalsContextValue {
  data: CapabilityProposalsPublic | undefined
  isLoading: boolean
  isError: boolean
  error: unknown
  refetch: () => void
  /** Re-read the list once, if it has not been re-read for a missing match. */
  recheckOnce: () => void
}

const CapabilityProposalsContext =
  createContext<CapabilityProposalsContextValue | null>(null)

/**
 * The session's capability proposals, for every card in its messages (plan
 * §3.4): one query per session rather than one per card, kept live by the
 * `capability_proposal_updated` event. Mounted by the session page only — a
 * guest or a webapp viewer does not own the session and gets no actions.
 */
export function CapabilityProposalsProvider({
  sessionId,
  children,
}: {
  sessionId: string
  children: ReactNode
}) {
  const queryClient = useQueryClient()
  const query = useQuery({
    queryKey: capabilityProposalsQueryKey(sessionId),
    queryFn: () => CapabilitiesService.listCapabilityProposals({ sessionId }),
  })

  // `useEventSubscription` keeps the first handler it was given, so the
  // handler reads the current session through a ref.
  const sessionRef = useRef(sessionId)
  sessionRef.current = sessionId
  useEventSubscription(EventTypes.CAPABILITY_PROPOSAL_UPDATED, (event) => {
    const proposal = event.meta?.proposal as
      | CapabilityProposalPublic
      | undefined
    if (!proposal || proposal.session_id !== sessionRef.current) return
    putCapabilityProposal(queryClient, proposal)
    if (
      proposal.state === "ready" ||
      proposal.state === "undone" ||
      proposal.state === "needs_signin" ||
      proposal.state === "failed"
    ) {
      // The Finish setup strip and the addons card read the install set; a
      // sign-in or failure follows a partial link and credential write.
      invalidateAddons(queryClient, proposal.agent_id, { credentials: true })
    }
  })

  // One re-read per session for a block that found no match.
  const recheckedFor = useRef<string | null>(null)
  const recheckOnce = useCallback(() => {
    const id = sessionRef.current
    if (recheckedFor.current === id) return
    recheckedFor.current = id
    void queryClient.invalidateQueries({
      queryKey: capabilityProposalsQueryKey(id),
    })
  }, [queryClient])

  const { data, isLoading, isError, error, refetch } = query
  const value = useMemo<CapabilityProposalsContextValue>(
    () => ({
      data,
      isLoading,
      isError,
      error,
      refetch: () => void refetch(),
      recheckOnce,
    }),
    [data, isLoading, isError, error, refetch, recheckOnce],
  )

  return (
    <CapabilityProposalsContext.Provider value={value}>
      {children}
    </CapabilityProposalsContext.Provider>
  )
}

export type ProposalMatch =
  | { status: "unavailable" }
  | { status: "loading" }
  | { status: "error"; error: unknown; refetch: () => void }
  | { status: "unmatched" }
  | { status: "matched"; proposal: CapabilityProposalPublic }

/**
 * The proposal a `capabilities_propose` tool event stands for (plan §3.4):
 * the k-th proposal of message M with the same `ref`; failing that (a live
 * stream, M unknown) the session's newest with the same `ref` and `reason`.
 * The tool input is used for matching only — nothing from it is rendered.
 */
export function useMatchedCapabilityProposal({
  messageId,
  occurrence,
  ref,
  reason,
}: {
  messageId?: string
  occurrence: number
  ref?: string
  reason?: string
}): ProposalMatch {
  const ctx = useContext(CapabilityProposalsContext)
  if (!ctx) return { status: "unavailable" }
  if (ctx.isError && !ctx.data) {
    return { status: "error", error: ctx.error, refetch: ctx.refetch }
  }
  if (!ctx.data) return { status: "loading" }
  if (!ref) return { status: "unmatched" }

  const proposals = ctx.data.data
  if (messageId) {
    const own = proposals.filter(
      (p) => p.message_id === messageId && p.ref === ref,
    )
    const hit = own[occurrence]
    if (hit) return { status: "matched", proposal: hit }
  }
  for (let i = proposals.length - 1; i >= 0; i--) {
    const p = proposals[i]
    if (p.ref === ref && p.reason === (reason || "")) {
      return { status: "matched", proposal: p }
    }
  }
  return { status: "unmatched" }
}

/**
 * A dropped creation event leaves a settled block unmatched for good. Once it
 * is known to be unmatched (`active`), re-read the list one time per session.
 */
export function useRecheckWhenUnmatched(active: boolean): void {
  const ctx = useContext(CapabilityProposalsContext)
  const recheckOnce = ctx?.recheckOnce
  useEffect(() => {
    if (active) recheckOnce?.()
  }, [active, recheckOnce])
}
