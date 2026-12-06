import { useMutation, useQueryClient } from "@tanstack/react-query"

import { CapabilitiesService, type CapabilityProposalPublic } from "@/client"
import useCustomToast from "@/hooks/useCustomToast"
import { getErrorMessage } from "@/utils"
import { invalidateAddons } from "@/utils/addons"
import { apiErrorCode } from "@/utils/apiErrorCode"
import {
  capabilityProposalsQueryKey,
  putCapabilityProposal,
  TRUSTED_SOURCES_QUERY_KEY,
} from "@/utils/capabilities"

export type ProposalAction =
  | { kind: "install"; remember?: "agent" | "user" }
  | { kind: "dismiss" }
  | { kind: "retry" }
  | { kind: "skipSignin" }
  | { kind: "refresh" }
  | { kind: "undo" }

/** The clicked button's label while its write is in flight (UI spec S1). */
export const PENDING_LABEL: Record<ProposalAction["kind"], string> = {
  install: "Starting install…",
  dismiss: "Dismissing…",
  retry: "Retrying…",
  skipSignin: "Skipping…",
  refresh: "Checking sign-in…",
  undo: "Removing…",
}

const FAILURE: Record<ProposalAction["kind"], string> = {
  install: "Couldn't start the install",
  dismiss: "Couldn't dismiss the proposal",
  retry: "Couldn't retry the install",
  skipSignin: "Couldn't skip the sign-in",
  refresh: "Couldn't check the sign-in",
  undo: "Couldn't remove the addon",
}

function run(proposalId: string, action: ProposalAction) {
  switch (action.kind) {
    case "install":
      return CapabilitiesService.installCapabilityProposal({
        proposalId,
        requestBody: action.remember
          ? { remember_source: action.remember }
          : {},
      })
    case "dismiss":
      return CapabilitiesService.dismissCapabilityProposal({ proposalId })
    case "retry":
      return CapabilitiesService.retryCapabilityProposal({ proposalId })
    case "skipSignin":
      return CapabilitiesService.skipSigninCapabilityProposal({ proposalId })
    case "refresh":
      return CapabilitiesService.refreshCapabilityProposal({ proposalId })
    case "undo":
      return CapabilitiesService.undoCapabilityProposal({ proposalId })
  }
}

/**
 * Every write the capability card makes, as one mutation: any pending write
 * disables the whole action row, and `variables` names the clicked button.
 * The response replaces the proposal in the session's list; the event that
 * follows does the same, so either order lands on the same row.
 */
export function useCapabilityProposalActions(
  proposal: CapabilityProposalPublic,
  { onItemChanged }: { onItemChanged: () => void },
) {
  const queryClient = useQueryClient()
  const { showSuccessToast, showErrorToast } = useCustomToast()
  const title = proposal.item?.title || "the addon"

  const refetch = () =>
    queryClient.invalidateQueries({
      queryKey: capabilityProposalsQueryKey(proposal.session_id),
    })

  return useMutation({
    mutationFn: (action: ProposalAction) => run(proposal.id, action),
    onSuccess: (updated, action) => {
      putCapabilityProposal(queryClient, updated)
      if (action.kind === "install" && action.remember) {
        void queryClient.invalidateQueries({
          queryKey: TRUSTED_SOURCES_QUERY_KEY,
        })
        const source = proposal.item?.source.name || "This source"
        showSuccessToast(
          `Installing. ${source} now installs without asking — change it in Settings › Security.`,
        )
      }
      if (action.kind === "undo") {
        invalidateAddons(queryClient, proposal.agent_id, { credentials: true })
        showSuccessToast(`Removed ${title}`)
      }
    },
    onError: (error, action) => {
      const code = apiErrorCode(error)
      void refetch()
      if (code === "item_changed") {
        // The refreshed item arrives with the event; the card says why the
        // click did nothing and waits for the next one.
        onItemChanged()
        return
      }
      if (code === "invalid_transition") {
        // A sign-in completed server-side already moved it on.
        if (action.kind !== "refresh") {
          showErrorToast("This proposal changed elsewhere")
        }
        return
      }
      if (code === "source_not_trustable") {
        showErrorToast("This source can't be trusted for auto-install")
        return
      }
      showErrorToast(getErrorMessage(error, FAILURE[action.kind]))
    },
  })
}
