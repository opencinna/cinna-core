import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import {
  AlertTriangle,
  ChevronDown,
  ChevronUp,
  KeyRound,
  RefreshCw,
} from "lucide-react"
import { type ReactNode, useId, useState } from "react"

import { CredentialsService, type OAuthMetadataResponse } from "@/client"
import type { RowStatusTone } from "@/components/Common/ListRow"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import { RelativeTime } from "@/components/Common/RelativeTime"
import { StatusDot } from "@/components/Common/StatusDot"
import { Alert, AlertDescription } from "@/components/ui/alert"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { LoadingButton } from "@/components/ui/loading-button"
import { Skeleton } from "@/components/ui/skeleton"
import useCustomToast from "@/hooks/useCustomToast"
import { cn } from "@/lib/utils"
import { getErrorMessage } from "@/utils"
import { apiErrorCode } from "@/utils/apiErrorCode"
import { OAuthAppSelect } from "./OAuthAppSelect"

interface OAuthCredentialFieldsProps {
  credentialType: string
  credentialId: string
}

// The account each Google type connects, for the card's description.
const CREDENTIAL_TYPE_NAMES: Record<string, string> = {
  gmail_oauth: "Gmail",
  gmail_oauth_readonly: "Gmail (Read-Only)",
  gdrive_oauth: "Google Drive",
  gdrive_oauth_readonly: "Google Drive (Read-Only)",
  gcalendar_oauth: "Google Calendar",
  gcalendar_oauth_readonly: "Google Calendar (Read-Only)",
  gmeet_oauth: "Google Meet",
  gmeet_oauth_readonly: "Google Meet (Read-Only)",
  gtasks_oauth: "Google Tasks",
}

type AuthStatus = NonNullable<OAuthMetadataResponse["status"]>

const STATUS_DOT: Record<AuthStatus, { tone: RowStatusTone; label: string }> = {
  ready: { tone: "on", label: "Connected" },
  pending_authorization: { tone: "off", label: "Not connected" },
  reauth_required: { tone: "warning", label: "Reconnect required" },
  app_disabled: { tone: "error", label: "Application disabled" },
}

/** Authorize refusals that mean the card's picture is stale. */
const STALE_CODES = new Set(["oauth_app_disabled", "oauth_app_required"])

function statusOf(metadata: OAuthMetadataResponse): AuthStatus {
  if (metadata.status) return metadata.status
  if (metadata.needs_reauthorization) return "reauth_required"
  return metadata.user_email ? "ready" : "pending_authorization"
}

/** A string userinfo claim, or `null` when absent or empty. */
function claim(
  identity: OAuthMetadataResponse["identity"],
  key: string,
): string | null {
  const value = identity?.[key]
  return typeof value === "string" && value.trim() ? value : null
}

/** Epoch seconds from the metadata (not a wire string, so no zone issue). */
const fromEpoch = (seconds: number) => new Date(seconds * 1000)

function Fact({
  label,
  labelId,
  children,
}: {
  label: string
  labelId?: string
  children: ReactNode
}) {
  return (
    <>
      <dt id={labelId} className="text-muted-foreground">
        {label}
      </dt>
      <dd className="min-w-0 break-words">{children}</dd>
    </>
  )
}

/**
 * The Authorization card of an OAuth credential (S4): Google types and
 * `oauth2_app`. Status dot, the facts of the grant (for an app: which
 * application, and who the user is connected as there), what blocks use, the
 * granted scopes, and Connect / Reconnect + Refresh token.
 */
export function OAuthCredentialFields({
  credentialType,
  credentialId,
}: OAuthCredentialFieldsProps) {
  const isApp = credentialType === "oauth2_app"
  const queryClient = useQueryClient()
  const { showSuccessToast, showErrorToast } = useCustomToast()
  const [showScopes, setShowScopes] = useState(false)
  const appLabelId = useId()

  const metadataQuery = useQuery({
    queryKey: ["oauthMetadata", credentialId],
    queryFn: () => CredentialsService.getOauthMetadata({ credentialId }),
  })
  const metadata = metadataQuery.data

  const invalidate = () => {
    void queryClient.invalidateQueries({
      queryKey: ["oauthMetadata", credentialId],
    })
    void queryClient.invalidateQueries({ queryKey: ["credentials"] })
    void queryClient.invalidateQueries({
      queryKey: ["credential", credentialId],
    })
  }

  const app = metadata?.oauth_app ?? null
  const providerName = isApp ? app?.name || "the provider" : "Google"

  const authorizeMutation = useMutation({
    mutationFn: () => CredentialsService.oauthAuthorize({ credentialId }),
    onSuccess: (data) => {
      const width = 600
      const height = 700
      const left = window.screenX + (window.outerWidth - width) / 2
      const top = window.screenY + (window.outerHeight - height) / 2
      const popup = window.open(
        data.authorization_url,
        "oauth-authorization",
        `width=${width},height=${height},left=${left},top=${top}`,
      )
      if (!popup) {
        showErrorToast(
          "Failed to open authorization window. Please allow popups.",
        )
        return
      }
      // Refresh the card once the provider's window is closed.
      const checkPopup = setInterval(() => {
        if (popup.closed) {
          clearInterval(checkPopup)
          invalidate()
        }
      }, 500)
    },
    onError: (error) => {
      const code = apiErrorCode(error)
      if (code && STALE_CODES.has(code)) {
        showErrorToast(getErrorMessage(error, "Can't connect right now"))
        void metadataQuery.refetch()
        return
      }
      showErrorToast(getErrorMessage(error, "Couldn't start the authorization"))
    },
  })

  const refreshMutation = useMutation({
    mutationFn: () => CredentialsService.refreshOauthToken({ credentialId }),
    onSuccess: () => showSuccessToast("Token refreshed"),
    onError: (error) => {
      showErrorToast(getErrorMessage(error, "Couldn't refresh the token"))
    },
    onSettled: invalidate,
  })

  const description = isApp
    ? app
      ? `Connect your ${app.name} account`
      : "Choose an application, then connect your account"
    : `Connect your ${CREDENTIAL_TYPE_NAMES[credentialType] || "Google"} account`

  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="flex items-center gap-2 min-w-0">
          <KeyRound className="h-5 w-5 shrink-0" />
          Authorization
        </CardTitle>
        <CardDescription>{description}</CardDescription>
      </CardHeader>
      <CardContent>
        {metadataQuery.isError && !metadata ? (
          <QueryErrorAlert
            error={metadataQuery.error}
            fallback="Couldn't load the authorization status"
            onRetry={() => metadataQuery.refetch()}
            compact
          />
        ) : !metadata ? (
          <div className="space-y-3">
            <Skeleton className="h-5 w-32" />
            <Skeleton className="h-5 w-full" />
            <Skeleton className="h-5 w-2/3" />
          </div>
        ) : (
          <AuthorizationBody
            metadata={metadata}
            isApp={isApp}
            credentialId={credentialId}
            appLabelId={appLabelId}
            providerName={providerName}
            showScopes={showScopes}
            onToggleScopes={() => setShowScopes((open) => !open)}
            authorizing={authorizeMutation.isPending}
            refreshing={refreshMutation.isPending}
            onAuthorize={() => authorizeMutation.mutate()}
            onRefresh={() => refreshMutation.mutate()}
          />
        )}
      </CardContent>
    </Card>
  )
}

function AuthorizationBody({
  metadata,
  isApp,
  credentialId,
  appLabelId,
  providerName,
  showScopes,
  onToggleScopes,
  authorizing,
  refreshing,
  onAuthorize,
  onRefresh,
}: {
  metadata: OAuthMetadataResponse
  isApp: boolean
  credentialId: string
  appLabelId: string
  providerName: string
  showScopes: boolean
  onToggleScopes: () => void
  authorizing: boolean
  refreshing: boolean
  onAuthorize: () => void
  onRefresh: () => void
}) {
  const status = statusOf(metadata)
  const app = metadata.oauth_app ?? null
  // Decide "no grant yet" from the data: the backend reports app_disabled
  // before it looks for a token, so status alone hides a never-granted
  // credential whose app was disabled.
  const noGrant = metadata.expires_at == null && metadata.granted_at == null
  const pending = status === "pending_authorization" || noGrant
  const granted = !pending && metadata.granted_at != null
  const identity = metadata.identity
  const name = claim(identity, "name")
  const email = claim(identity, "email")
  const login = claim(identity, "preferred_username")
  const expired =
    metadata.expires_at != null && metadata.expires_at * 1000 < Date.now()
  const blocked = status === "app_disabled" || (isApp && !app)

  let blocker: string | null = null
  let lastError: string | null = null
  if (status === "app_disabled") {
    blocker = `An administrator disabled ${app?.name || "this application"}. Agents can't use this credential until it is enabled again.`
  } else if (isApp && !app && !pending) {
    blocker = "This credential has no application. Delete it and add a new one."
  } else if (status === "reauth_required") {
    blocker = `Access to ${providerName} expired or was revoked. Reconnect to restore it.`
    lastError = metadata.refresh_error || null
  } else if (metadata.refresh_error) {
    blocker = `The last token refresh failed: ${metadata.refresh_error}`
  }

  return (
    <div className="space-y-4">
      <StatusDot {...STATUS_DOT[status]} />

      <dl className="grid grid-cols-[auto_1fr] items-center gap-x-4 gap-y-2 text-sm">
        {isApp && (
          <Fact label="Application" labelId={appLabelId}>
            {pending ? (
              <OAuthAppSelect
                credentialId={credentialId}
                current={app}
                labelId={appLabelId}
              />
            ) : (
              app?.name || "Not set"
            )}
          </Fact>
        )}
        {isApp
          ? granted && (
              <>
                {name && <Fact label="Name">{name}</Fact>}
                {email && <Fact label="Email">{email}</Fact>}
                {login && <Fact label="Login">{login}</Fact>}
                {!name && !email && !login && (
                  <Fact label="Account">
                    <span className="text-muted-foreground">
                      Not reported by the provider
                    </span>
                  </Fact>
                )}
              </>
            )
          : metadata.user_email && (
              <Fact label="Account">{metadata.user_email}</Fact>
            )}
        {!pending && metadata.expires_at != null && (
          <Fact label="Expires">
            <RelativeTime
              timestamp={fromEpoch(metadata.expires_at)}
              showTooltip
              fallback="soon"
              className={cn(expired && "text-warning")}
            />
          </Fact>
        )}
        {!pending && metadata.granted_at != null && (
          <Fact label="Connected">
            <RelativeTime
              timestamp={fromEpoch(metadata.granted_at)}
              showTooltip
            />
          </Fact>
        )}
      </dl>

      {blocker && (
        <Alert>
          <AlertTriangle />
          <AlertDescription className="break-words">
            <p>{blocker}</p>
            {lastError && (
              <p className="text-xs text-muted-foreground">
                Last error: {lastError}
              </p>
            )}
          </AlertDescription>
        </Alert>
      )}

      {!pending && metadata.scopes && metadata.scopes.length > 0 && (
        <div className="border-t pt-3">
          <button
            type="button"
            onClick={onToggleScopes}
            aria-expanded={showScopes}
            className="flex w-full items-center justify-between text-sm text-muted-foreground transition-colors hover:text-foreground"
          >
            <span>Granted scopes ({metadata.scopes.length})</span>
            {showScopes ? (
              <ChevronUp className="h-4 w-4" />
            ) : (
              <ChevronDown className="h-4 w-4" />
            )}
          </button>
          {showScopes && (
            <ul className="mt-2 space-y-1 rounded-lg border bg-muted/30 p-3 text-xs text-muted-foreground">
              {metadata.scopes.map((scope) => (
                <li key={scope} className="break-all">
                  {scope}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}

      <div className="flex flex-wrap gap-2 border-t pt-4">
        {pending ? (
          <LoadingButton
            type="button"
            loading={authorizing}
            disabled={blocked}
            onClick={onAuthorize}
          >
            {authorizing
              ? `Opening ${providerName}…`
              : `Connect to ${providerName}`}
          </LoadingButton>
        ) : (
          <LoadingButton
            type="button"
            variant="outline"
            loading={authorizing}
            disabled={blocked}
            onClick={onAuthorize}
          >
            {authorizing ? `Opening ${providerName}…` : "Reconnect"}
          </LoadingButton>
        )}
        {status === "ready" && (
          <LoadingButton
            type="button"
            variant="outline"
            loading={refreshing}
            disabled={blocked}
            onClick={onRefresh}
          >
            {!refreshing && <RefreshCw className="h-4 w-4" />}
            {refreshing ? "Refreshing…" : "Refresh token"}
          </LoadingButton>
        )}
      </div>
    </div>
  )
}
