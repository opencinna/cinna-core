import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { type ReactNode, useId } from "react"

import {
  type AddonCredentialIssuePublic,
  CredentialsService,
  OauthAppsService,
} from "@/client"
import {
  NO_OAUTH_APP_SHORT,
  noOAuthAppSentence,
} from "@/components/Agents/Addons/PluginCredentialSlots"
import { PendingSlot } from "@/components/Catalog/PendingSlot"
import { SkillCredentialSlotRow } from "@/components/Catalog/SkillCredentialSlotRow"
import { OAuthAppSelect } from "@/components/Credentials/CredentialFields/OAuthAppSelect"
import { Button } from "@/components/ui/button"
import useCustomToast from "@/hooks/useCustomToast"
import { useOAuthPopup } from "@/hooks/useOAuthPopup"
import { getErrorMessage } from "@/utils"
import { invalidateAddons } from "@/utils/addons"
import { ISSUE_REASON_COPY } from "@/utils/skillCredentials"

/** Shared so the dialog can hold itself open while any row authorizes. */
export const AUTHORIZE_MUTATION_KEY = ["finish-setup-authorize"] as const

interface FinishSetupSlotRowProps {
  agentId: string
  issue: AddonCredentialIssuePublic
  /** Called once the sign-in popup has closed, after the row's own refetch. */
  onAuthorized?: () => void
}

/**
 * One unusable slot of an installed marketplace plugin, with the one way to
 * fix it from the chat (S11). Only an `oauth2_app` slot whose placeholder
 * credential exists (`credential_id`, set for `not_configured`) and that some
 * OAuth application serves gets a control: Sign in, with the matched app
 * already chosen, and a picker beside it when more than one app serves the
 * slot. Every other slot says why it is unusable; the dialog's footer link
 * covers those.
 */
export function FinishSetupSlotRow({
  agentId,
  issue,
  onAuthorized,
}: FinishSetupSlotRowProps) {
  const queryClient = useQueryClient()
  const { showErrorToast } = useCustomToast()
  const appLabelId = useId()

  const credentialId = issue.credential_id || null
  const isApp = issue.type === "oauth2_app"
  // The placeholder's app, else the slot's top match (server-side).
  const app = issue.oauth_app ?? null
  const canAuthorize = isApp && !!credentialId && !!app

  // Only to know whether there is a choice to offer; the top match is
  // already `issue.oauth_app`.
  const matches = useQuery({
    queryKey: ["oauth-apps", "match", issue.slot],
    queryFn: () => OauthAppsService.matchOauthApps({ serviceUri: issue.slot }),
    enabled: canAuthorize,
  })
  const candidates = matches.data?.data ?? []

  const refresh = () => {
    invalidateAddons(queryClient, agentId, { credentials: true })
    if (credentialId) {
      void queryClient.invalidateQueries({
        queryKey: ["oauthMetadata", credentialId],
      })
      void queryClient.invalidateQueries({
        queryKey: ["credential", credentialId],
      })
    }
  }

  // The slot leaves the list once the refetch sees the grant.
  const popup = useOAuthPopup({
    onClosed: () => {
      refresh()
      onAuthorized?.()
    },
  })
  const waiting = popup.waiting

  const authorize = useMutation({
    mutationKey: AUTHORIZE_MUTATION_KEY,
    mutationFn: async () => {
      if (!credentialId || !app) throw new Error("Nothing to authorize")
      // A placeholder created before any app served its slot has none yet;
      // the matched app is the one the row offers, so record it first.
      const metadata = await CredentialsService.getOauthMetadata({
        credentialId,
      })
      if (!metadata.oauth_app) {
        await CredentialsService.updateCredential({
          id: credentialId,
          requestBody: { credential_data: { oauth_app_id: app.id } },
        })
      }
      return CredentialsService.oauthAuthorize({ credentialId })
    },
    onSuccess: (data) => {
      if (!popup.open(data.authorization_url)) {
        showErrorToast(
          "Failed to open authorization window. Please allow popups.",
        )
      }
    },
    onError: (error) => {
      showErrorToast(getErrorMessage(error, "Couldn't start the sign-in"))
      refresh()
    },
  })

  const reason = ISSUE_REASON_COPY[issue.reason]
  let summary = reason.short
  let label = reason.sentence(issue.slot)
  if (isApp && credentialId && !app) {
    summary = NO_OAUTH_APP_SHORT
    label = noOAuthAppSentence(issue.slot)
  } else if (canAuthorize && app) {
    summary = `Sign in with ${app.name}`
  }

  let action: ReactNode = null
  if (canAuthorize && app && credentialId) {
    const pending = authorize.isPending
      ? "Opening sign-in…"
      : waiting
        ? "Waiting for sign-in…"
        : null
    action = (
      <div className="flex items-center gap-2">
        {candidates.length > 1 && (
          <>
            <span id={appLabelId} className="sr-only">
              OAuth application for {issue.slot}
            </span>
            <OAuthAppSelect
              credentialId={credentialId}
              current={{ id: app.id, name: app.name, enabled: true }}
              labelId={appLabelId}
              candidates={candidates}
              onChanged={refresh}
              triggerClassName="h-7 w-40 min-w-0"
            />
          </>
        )}
        {pending ? (
          <PendingSlot label={pending} />
        ) : (
          <Button size="sm" onClick={() => authorize.mutate()}>
            Sign in
          </Button>
        )}
      </div>
    )
  }

  return (
    <SkillCredentialSlotRow
      slot={issue.slot}
      type={issue.type}
      status={{ tone: "warning", label }}
      summary={summary}
      action={action}
    />
  )
}
