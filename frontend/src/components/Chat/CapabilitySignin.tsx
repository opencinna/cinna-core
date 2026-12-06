import { useMutation } from "@tanstack/react-query"

import { type CapabilitySignin, McpProvidersService } from "@/client"
import { PendingSlot } from "@/components/Catalog/PendingSlot"
import { SkillCredentialSlotRow } from "@/components/Catalog/SkillCredentialSlotRow"
import { ListRowGroup } from "@/components/Common/ListRow"
import { Button } from "@/components/ui/button"
import useCustomToast from "@/hooks/useCustomToast"
import { useOAuthPopup } from "@/hooks/useOAuthPopup"
import { getErrorMessage } from "@/utils"
import { FinishSetupSlotRow } from "./FinishSetupSlotRow"

/**
 * An MCP server connected with `oauth_dcr`: its sign-in goes through the MCP
 * provider's authorize route, not the credential OAuth the other rows use.
 */
function McpSigninRow({
  entry,
  onAuthorized,
}: {
  entry: CapabilitySignin
  onAuthorized: () => void
}) {
  const { showErrorToast } = useCustomToast()
  const popup = useOAuthPopup({ onClosed: onAuthorized })
  const credentialId = entry.credential_id || null

  const authorize = useMutation({
    mutationFn: () => {
      if (!credentialId) throw new Error("Nothing to sign in to")
      return McpProvidersService.oauthAuthorize({ credentialId })
    },
    onSuccess: (data) => {
      if (!popup.open(data.authorize_url)) {
        showErrorToast(
          "Failed to open authorization window. Please allow popups.",
        )
      }
    },
    onError: (error) =>
      showErrorToast(getErrorMessage(error, "Couldn't start the sign-in")),
  })

  const pending = authorize.isPending
    ? "Opening sign-in…"
    : popup.waiting
      ? "Waiting for sign-in…"
      : null

  return (
    <SkillCredentialSlotRow
      slot={entry.slot}
      // The credential this sign-in fills is an MCP provider connection.
      type="mcp_provider"
      status={{ tone: "warning", label: "Sign-in needed" }}
      summary={
        entry.oauth_app?.name
          ? `Sign in with ${entry.oauth_app.name}`
          : "Sign-in needed"
      }
      action={
        !credentialId ? null : pending ? (
          <PendingSlot label={pending} />
        ) : (
          <Button size="sm" onClick={() => authorize.mutate()}>
            Sign in
          </Button>
        )
      }
    />
  )
}

/**
 * The `needs_signin` state block: one row per slot the install left
 * unconnected, through the same row the Finish setup dialog uses. A sign-in
 * is always a click — never an automatic popup.
 */
export function CapabilitySigninList({
  agentId,
  signin,
  onAuthorized,
}: {
  agentId: string
  signin: CapabilitySignin[]
  onAuthorized: () => void
}) {
  return (
    <div className="space-y-1.5">
      <p className="text-xs font-medium">Sign in to finish setup</p>
      <ListRowGroup>
        {signin.map((entry) => {
          if (entry.connected) {
            return (
              <SkillCredentialSlotRow
                key={entry.slot}
                slot={entry.slot}
                type={entry.type === "mcp_oauth" ? "mcp_provider" : entry.type}
                status={{ tone: "on", label: "Connected" }}
                summary="Connected"
              />
            )
          }
          if (entry.type === "mcp_oauth") {
            return (
              <McpSigninRow
                key={entry.slot}
                entry={entry}
                onAuthorized={onAuthorized}
              />
            )
          }
          return (
            <FinishSetupSlotRow
              key={entry.slot}
              agentId={agentId}
              issue={{
                slot: entry.slot,
                type: entry.type,
                reason: "not_configured",
                credential_id: entry.credential_id,
                oauth_app: entry.oauth_app,
              }}
              onAuthorized={onAuthorized}
            />
          )
        })}
      </ListRowGroup>
    </div>
  )
}
