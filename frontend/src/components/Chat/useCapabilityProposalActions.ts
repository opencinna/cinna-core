import { useMutation, useQueryClient } from "@tanstack/react-query"

import { CapabilitiesService, type CapabilityProposalPublic } from "@/client"
import useCustomToast from "@/hooks/useCustomToast"
import { getErrorMessage } from "@/utils"
import { invalidateAddons } from "@/utils/addons"
import { apiErrorCode } from "@/utils/apiErrorCode"
import {
  ACTION_PENDING_LABEL,
  capabilityProposalsQueryKey,
  type PrimaryAction,
  putCapabilityProposal,
  TRUSTED_SOURCES_QUERY_KEY,
} from "@/utils/capabilities"

export type ProposalAction =
  | { kind: "act"; action: PrimaryAction; remember?: "agent" | "user" }
  | { kind: "dismiss" }
  | { kind: "retry" }
  | { kind: "skipSignin" }
  | { kind: "refresh" }
  | { kind: "undo" }

type OtherKind = Exclude<ProposalAction["kind"], "act">

/** The clicked button's label while its write is in flight (UI spec S1). */
export function pendingLabel(action: ProposalAction): string {
  return action.kind === "act"
    ? ACTION_PENDING_LABEL[action.action]
    : PENDING_LABEL[action.kind]
}

const PENDING_LABEL: Record<OtherKind, string> = {
  dismiss: "Dismissing…",
  retry: "Retrying…",
  skipSignin: "Skipping…",
  refresh: "Checking sign-in…",
  undo: "Removing…",
}

const ACT_FAILURE: Record<PrimaryAction, string> = {
  install: "Couldn't start the install",
  connect: "Couldn't start connecting",
  use_in_chat: "Couldn't share the article",
  delegate: "Couldn't delegate",
  install_agent: "Couldn't install the agent",
}

function failure(action: ProposalAction): string {
  return action.kind === "act"
    ? ACT_FAILURE[action.action]
    : FAILURE[action.kind]
}

const FAILURE: Record<OtherKind, string> = {
  dismiss: "Couldn't dismiss the proposal",
  retry: "Couldn't retry the install",
  skipSignin: "Couldn't skip the sign-in",
  refresh: "Couldn't check the sign-in",
  undo: "Couldn't remove the addon",
}

function run(proposalId: string, action: ProposalAction) {
  switch (action.kind) {
    case "act":
      return CapabilitiesService.actCapabilityProposal({
        proposalId,
        requestBody: action.remember
          ? { action: action.action, remember_source: action.remember }
          : { action: action.action },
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
      if (action.kind === "act" && action.remember) {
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
      if (code === "action_not_available") {
        showErrorToast("This action isn't available any more")
        return
      }
      if (code === "not_found") {
        showErrorToast(
          `${proposal.item?.title || "This item"} is no longer available`,
        )
        return
      }
      showErrorToast(getErrorMessage(error, failure(action)))
    },
  })
}
