import { useMutation, useQuery } from "@tanstack/react-query"
import {
  AlertTriangle,
  CheckCircle2,
  Loader2,
  LogOut,
  Monitor,
  ShieldCheck,
  ShieldX,
  Smartphone,
  UserCircle2,
} from "lucide-react"
import { useEffect, useRef, useState } from "react"
import { ApiError, UsersService } from "@/client"
import { ConsentShell } from "@/components/Auth/ConsentShell"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardFooter,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import {
  redirectToLoginPreservingTarget,
  signOutAndReturnHere,
} from "@/hooks/useAuth"
import { cinnaConnectDeepLink } from "@/utils"

/** Non-secret metadata returned by the consent-request endpoint. */
export interface NativeAuthRequestInfo {
  device_name?: string | null
  platform?: string | null
  app_version?: string | null
  client_kind?: string | null
  /** The account this sign-in is for (OIDC `login_hint`); null when unnamed. */
  expected_email?: string | null
}

/** The server's refusal of an approve by an account other than the expected one. */
const ACCOUNT_MISMATCH = "account_mismatch"
/** The server's refusal of a deny on a named client by a non-owner. */
const CLIENT_FORBIDDEN = "client_not_found_or_forbidden"

const errorDetail = (error: unknown): unknown =>
  error instanceof ApiError
    ? (error.body as { detail?: unknown } | null)?.detail
    : undefined

const sameEmail = (a: string, b: string) =>
  a.trim().toLowerCase() === b.trim().toLowerCase()

interface NativeAuthConsentPageProps {
  /** The opaque consent-request nonce from the URL. */
  nonce: string
  /** Fetch non-secret display metadata for the pending request. */
  getRequest: (nonce: string) => Promise<NativeAuthRequestInfo>
  /** Submit the user's approve/deny decision; resolves with the app redirect URL. */
  submitConsent: (
    nonce: string,
    action: "approve" | "deny",
  ) => Promise<{ redirect_to: string }>
  /** React Query key namespace so the two surfaces don't collide in cache. */
  queryKeyPrefix: string
  /**
   * Paint the server's brand theme (logo, background, colors). Opt-in per
   * route; the Cinna Desktop and Cinna Mobile consent routes both opt in.
   */
  branded?: boolean
}

/**
 * Shared consent screen for native-client OAuth flows (Cinna Desktop and Cinna
 * Mobile). The desktop and app surfaces share backing storage and logic; this
 * component is parameterized only by which service endpoints to call. The
 * "desktop" vs "mobile" copy is driven by the backend-derived `client_kind`.
 */
export function NativeAuthConsentPage({
  nonce,
  getRequest,
  submitConsent,
  queryKeyPrefix,
  branded = false,
}: NativeAuthConsentPageProps) {
  const [authorized, setAuthorized] = useState(false)
  const [denied, setDenied] = useState(false)
  // "Use another account" waits (≤ 2 s) for the server logout before it
  // navigates; the page stays inert meanwhile.
  const [signingOut, setSigningOut] = useState(false)
  // Backstop for the client-side compare: the server refused an approve with
  // `account_mismatch`, so show the mismatch state whatever the compare said.
  const [serverMismatch, setServerMismatch] = useState(false)
  // The server refusal swaps the footer and unmounts the Approve the user
  // just pressed: focus moves to the new primary instead of <body>.
  const mismatchPrimaryRef = useRef<HTMLButtonElement>(null)
  useEffect(() => {
    if (serverMismatch) mismatchPrimaryRef.current?.focus()
  }, [serverMismatch])

  const {
    data: requestInfo,
    isLoading,
    error,
  } = useQuery({
    queryKey: [queryKeyPrefix, nonce],
    queryFn: () => getRequest(nonce),
    retry: false,
  })

  // The account the consent will be granted for. Shares the global
  // ["currentUser"] cache key so it reuses any already-fetched profile.
  const { data: currentUser, isLoading: currentUserLoading } = useQuery({
    queryKey: ["currentUser"],
    queryFn: () => UsersService.readUserMe(),
    retry: false,
  })

  const consentMutation = useMutation({
    mutationFn: (action: "approve" | "deny") => submitConsent(nonce, action),
    onSuccess: (data, action) => {
      if (action === "approve") {
        setAuthorized(true)
      } else {
        setDenied(true)
      }
      // Redirect to the native app's callback (loopback or custom scheme)
      window.location.href = data.redirect_to
    },
    onError: (error: unknown, action) => {
      const status = error instanceof ApiError ? error.status : undefined
      const detail = errorDetail(error)
      // Both refusals below are about *which* account is signed in, not a
      // dead session: stay on the page (no sign-out bounce).
      if (status === 403 && detail === ACCOUNT_MISMATCH) {
        setServerMismatch(true)
        return
      }
      if (status === 403 && action === "deny" && detail === CLIENT_FORBIDDEN) {
        return
      }
      // Token may have expired between page load and click; bounce through
      // /login preserving the consent URL so the user lands back here.
      if (status === 401 || status === 403) {
        redirectToLoginPreservingTarget(requestInfo?.expected_email)
      }
    },
  })

  // After authorization or denial, try to close the tab.
  // Wait long enough for the browser to dispatch the redirect URL
  // (custom protocol URLs may need a moment) before attempting close.
  // window.close() only works for script-opened tabs.
  useEffect(() => {
    if (!authorized && !denied) return
    const timer = setTimeout(() => {
      window.close()
    }, 10000)
    return () => clearTimeout(timer)
  }, [authorized, denied])

  // Derived display copy: the backend classifies the client as "mobile" or
  // "desktop" from the (secret) redirect_uri scheme. Default to desktop.
  const clientKind = requestInfo?.client_kind ?? "desktop"
  const isMobile = clientKind === "mobile"
  const appLabel = isMobile ? "Cinna Mobile" : "Cinna Desktop"
  const appKindNoun = isMobile ? "mobile app" : "desktop app"
  const AppIcon = isMobile ? Smartphone : Monitor

  const expectedEmail = requestInfo?.expected_email || null
  const currentEmail = currentUser?.email || null
  const isMismatch =
    !!expectedEmail &&
    // An unknown current account (profile fetch failed) can't be shown to
    // match, so it takes the mismatch footer rather than offering Approve.
    (serverMismatch || !currentEmail || !sameEmail(currentEmail, expectedEmail))

  // A named account with the profile still loading: wait rather than flash
  // the normal state with Approve.
  if (isLoading || (expectedEmail && currentUserLoading)) {
    return <ConsentShell branded={branded} loading />
  }

  if (authorized) {
    return (
      <ConsentShell branded={branded}>
        <Card className="w-full max-w-md">
          <CardHeader className="text-center">
            <CheckCircle2 className="mx-auto h-12 w-12 text-success" />
            <CardTitle className="mt-2">Authorization Successful</CardTitle>
            <CardDescription>
              You can close this tab and return to {appLabel}.
            </CardDescription>
          </CardHeader>
          {/* Desktop only: `cinna://` is handled by Cinna Desktop, and there is
              no mobile handler for it — offering this button on mobile would
              advertise a link that does nothing. The desktop app also focuses
              itself on the OAuth callback, so this is a fallback for browsers
              that keep the tab in front, not the primary return path. */}
          {!isMobile && (
            <CardContent>
              <Button asChild variant="outline" className="w-full">
                <a href={cinnaConnectDeepLink()}>
                  <Monitor className="mr-2 h-4 w-4" />
                  Return to {appLabel}
                </a>
              </Button>
            </CardContent>
          )}
        </Card>
      </ConsentShell>
    )
  }

  if (denied) {
    return (
      <ConsentShell branded={branded}>
        <Card className="w-full max-w-md">
          <CardHeader className="text-center">
            <ShieldX className="mx-auto h-12 w-12 text-muted-foreground" />
            <CardTitle className="mt-2">Authorization Denied</CardTitle>
            <CardDescription>You can close this tab.</CardDescription>
          </CardHeader>
        </Card>
      </ConsentShell>
    )
  }

  if (error) {
    return (
      <ConsentShell branded={branded}>
        <Card className="w-full max-w-md">
          <CardHeader className="text-center">
            <AlertTriangle className="mx-auto h-12 w-12 text-destructive" />
            <CardTitle className="mt-2">Authorization Error</CardTitle>
            <CardDescription>
              {(error as Error).message ||
                `This link is invalid or has expired. Please restart the ${appLabel} authorization flow.`}
            </CardDescription>
          </CardHeader>
        </Card>
      </ConsentShell>
    )
  }

  const deviceLabel = requestInfo?.device_name as string | undefined
  const platform = requestInfo?.platform as string | undefined
  const appVersion = requestInfo?.app_version as string | undefined
  const busy = consentMutation.isPending || signingOut
  const denyPending =
    consentMutation.isPending && consentMutation.variables === "deny"

  const signOutAndContinue = () => {
    // Ends this browser's session first: clearing it locally alone would
    // restore the same account from the cookie on reload.
    setSigningOut(true)
    void signOutAndReturnHere(isMismatch ? expectedEmail : undefined)
  }

  const consentErrorMessage = (): string | null => {
    if (!consentMutation.isError) return null
    const detail = errorDetail(consentMutation.error)
    // The mismatch state itself is the message.
    if (detail === ACCOUNT_MISMATCH) {
      return isMismatch ? null : "This sign-in is for a different account."
    }
    if (detail === CLIENT_FORBIDDEN) {
      return isMismatch
        ? `This request can't be denied from ${currentEmail || "this account"}. Sign out and continue as ${expectedEmail} to deny it.`
        : "This request can't be denied from this account."
    }
    return (
      (consentMutation.error as Error).message ||
      "Something went wrong. Please try again."
    )
  }
  const errorMessage = consentErrorMessage()

  return (
    <ConsentShell branded={branded} paintBackground>
      <Card className="w-full max-w-md">
        <CardHeader className="text-center">
          <AppIcon className="mx-auto h-12 w-12 text-primary" />
          <CardTitle className="mt-2">Authorize {appLabel}</CardTitle>
          <CardDescription>
            {isMismatch
              ? `A ${appKindNoun} is asking to sign in to a different account.`
              : `A ${appKindNoun} is requesting access to your account.`}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          {isMismatch && expectedEmail ? (
            <div className="flex items-start gap-3 rounded-lg border border-warning/50 bg-muted/40 p-3">
              <AlertTriangle className="h-5 w-5 shrink-0 text-warning" />
              <p className="min-w-0 text-sm text-muted-foreground">
                This sign-in is for{" "}
                <span className="break-all font-medium text-foreground">
                  {expectedEmail}
                </span>
                .
                {currentEmail && (
                  <>
                    {" "}
                    You're signed in as{" "}
                    <span className="break-all font-medium text-foreground">
                      {currentEmail}
                    </span>
                    .
                  </>
                )}
              </p>
            </div>
          ) : (
            currentUser && (
              <div className="flex items-center gap-3 rounded-lg border bg-muted/40 p-3">
                <UserCircle2 className="h-5 w-5 shrink-0 text-muted-foreground" />
                <div className="min-w-0">
                  <p className="text-xs text-muted-foreground">Signed in as</p>
                  <p className="truncate text-sm font-medium">
                    {currentUser.full_name || currentUser.email}
                  </p>
                  {currentUser.full_name && (
                    <p className="truncate text-xs text-muted-foreground">
                      {currentUser.email}
                    </p>
                  )}
                </div>
              </div>
            )
          )}
          <div className="rounded-lg border p-4 space-y-3">
            {deviceLabel && (
              <div className="flex justify-between">
                <span className="text-sm text-muted-foreground">Device</span>
                <span className="text-sm font-medium">{deviceLabel}</span>
              </div>
            )}
            {platform && (
              <div className="flex justify-between">
                <span className="text-sm text-muted-foreground">Platform</span>
                <span className="text-sm font-medium capitalize">
                  {platform}
                </span>
              </div>
            )}
            {appVersion && (
              <div className="flex justify-between">
                <span className="text-sm text-muted-foreground">Version</span>
                <span className="text-sm font-medium">v{appVersion}</span>
              </div>
            )}
          </div>
          {!isMismatch && (
            <p className="text-sm text-muted-foreground text-center">
              This will allow {appLabel} to sign in using your account and
              access the platform on your behalf.
            </p>
          )}
        </CardContent>
        {isMismatch && expectedEmail ? (
          // Approve is absent, not disabled: only the expected account may
          // approve, and the primary action is how to become it.
          <CardFooter className="flex flex-col gap-2">
            <Button
              ref={mismatchPrimaryRef}
              className="w-full"
              onClick={signOutAndContinue}
              disabled={busy}
              aria-label={
                signingOut
                  ? "Signing out…"
                  : `Sign out and continue as ${expectedEmail}`
              }
            >
              {signingOut ? (
                <Loader2 className="mr-2 h-4 w-4 shrink-0 animate-spin" />
              ) : (
                <LogOut className="mr-2 h-4 w-4 shrink-0" />
              )}
              <span className="min-w-0 truncate">
                {signingOut
                  ? "Signing out…"
                  : `Sign out and continue as ${expectedEmail}`}
              </span>
            </Button>
            <Button
              variant="outline"
              className="w-full"
              onClick={() => consentMutation.mutate("deny")}
              disabled={busy}
            >
              {denyPending ? (
                <Loader2 className="mr-2 h-4 w-4 animate-spin" />
              ) : (
                <ShieldX className="mr-2 h-4 w-4" />
              )}
              Deny
            </Button>
          </CardFooter>
        ) : (
          <CardFooter className="flex gap-3">
            <Button
              variant="outline"
              className="flex-1"
              onClick={() => consentMutation.mutate("deny")}
              disabled={busy}
            >
              <ShieldX className="mr-2 h-4 w-4" />
              Deny
            </Button>
            <Button
              className="flex-1"
              onClick={() => consentMutation.mutate("approve")}
              disabled={busy}
            >
              {consentMutation.isPending ? (
                <Loader2 className="mr-2 h-4 w-4 animate-spin" />
              ) : (
                <ShieldCheck className="mr-2 h-4 w-4" />
              )}
              Approve
            </Button>
          </CardFooter>
        )}
        {errorMessage && (
          <div className="px-6 pb-4">
            <p className="text-sm text-destructive text-center break-words">
              {errorMessage}
            </p>
          </div>
        )}
        {/* In the mismatch state the primary is this same action,
            pre-addressed; one control per verb. */}
        {!isMismatch && (
          <div className="px-6 pb-6 text-center">
            <button
              type="button"
              onClick={signOutAndContinue}
              disabled={busy}
              className="text-sm text-muted-foreground underline-offset-4 hover:text-foreground hover:underline disabled:pointer-events-none disabled:opacity-50"
            >
              {signingOut ? "Signing out…" : "Use another account"}
            </button>
          </div>
        )}
      </Card>
    </ConsentShell>
  )
}
