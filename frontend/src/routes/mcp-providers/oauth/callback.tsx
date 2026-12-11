import { useMutation } from "@tanstack/react-query"
import { createFileRoute, Link, useNavigate } from "@tanstack/react-router"
import { Loader2 } from "lucide-react"
import { useEffect, useRef, useState } from "react"
import { z } from "zod"

import {
  ApiError,
  type MCPProviderOAuthCallbackRequest,
  McpProvidersService,
} from "@/client"
import { getErrorMessage } from "@/utils"
import { MCP_SIGN_IN_DIDNT_FINISH } from "@/utils/pluginNeeds"
import { announceSignIn } from "@/utils/signInChannel"

// Authorization-code callback for MCP provider (OAuth/DCR) credentials.
// The target authorization server redirects the browser here with
// (code, state); we forward them to POST /mcp-providers/oauth/callback and
// tell the page that began it: the opener window (the "Connect MCP Provider"
// flow's popup, mirroring the Google credential OAuth callback), or, for a
// popup that was given none, whoever waits on the sign-in channel. Where
// nobody does, this is an ordinary tab and goes on to the credential.
const searchSchema = z.object({
  code: z.string().optional(),
  state: z.string().optional(),
  // RFC 9207: the authorization server that answers, for the backend to check.
  iss: z.string().optional(),
  error: z.string().optional(),
})

export const Route = createFileRoute("/mcp-providers/oauth/callback")({
  component: McpProviderOAuthCallback,
  validateSearch: searchSchema,
})

const isSignedOut = (error: Error | null) =>
  error instanceof ApiError && error.status === 401

function callbackErrorMessage(error: Error): string {
  return isSignedOut(error)
    ? "You're signed out of Cinna. Sign in and start the sign-in again."
    : getErrorMessage(error, "An error occurred")
}

const CLOSE_WINDOW = "You can close this window now."

function McpProviderOAuthCallback() {
  const navigate = useNavigate()
  const search = Route.useSearch()
  // The authorization ``state`` is single-use on the backend: it is consumed on
  // the first POST /oauth/callback and the code is exchanged for a token. React
  // 18 StrictMode runs this effect twice in dev, which would fire a second
  // callback whose (now-consumed) state is rejected with a 400 — surfacing a
  // spurious "Authorization failed" even though the first call succeeded. Guard
  // so the callback is submitted exactly once per mount.
  const submittedRef = useRef(false)

  // Whether the page that began the sign-in is listening; null: not known yet.
  const [reported, setReported] = useState<boolean | null>(
    window.opener ? true : null,
  )

  const report = async (
    outcome: { credentialId: string } | { error: string },
    leave?: () => void,
  ) => {
    const ok = "credentialId" in outcome
    let heard = !!window.opener
    if (window.opener) {
      try {
        window.opener.postMessage(
          {
            type: ok
              ? "mcp_provider_oauth_success"
              : "mcp_provider_oauth_error",
            ...outcome,
          },
          window.location.origin,
        )
      } catch (e) {
        console.error("Failed to post message to opener:", e)
      }
    } else if (search.state) {
      heard = await announceSignIn(search.state, ok ? "succeeded" : "failed")
    }
    setReported(heard)
    if (heard) setTimeout(() => window.close(), ok ? 1000 : 2000)
    else leave?.()
  }

  const toCredentials = () => navigate({ to: "/credentials" })

  const callbackMutation = useMutation({
    mutationFn: (requestBody: MCPProviderOAuthCallbackRequest) =>
      McpProvidersService.oauthCallback({ requestBody }),
    onSuccess: (data) =>
      void report({ credentialId: data.credential_id }, () =>
        navigate({
          to: "/credential/$credentialId",
          params: { credentialId: data.credential_id },
        }),
      ),
    onError: (error: Error) =>
      void report(
        { error: callbackErrorMessage(error) },
        isSignedOut(error) ? undefined : toCredentials,
      ),
  })

  // biome-ignore lint/correctness/useExhaustiveDependencies: runs once, see the ref note.
  useEffect(() => {
    // Run exactly once, even under StrictMode's double-invoke (see ref note).
    if (submittedRef.current) return
    submittedRef.current = true

    if (search.error) {
      void report(
        { error: `Authorization failed: ${search.error}` },
        toCredentials,
      )
    } else if (search.code && search.state) {
      callbackMutation.mutate({
        code: search.code,
        state: search.state,
        iss: search.iss,
      })
    } else {
      void report(
        { error: "Missing authorization code or state parameter" },
        toCredentials,
      )
    }
  }, [])

  return (
    <div className="flex min-h-screen items-center justify-center">
      <div className="text-center space-y-4">
        {callbackMutation.isPending && (
          <>
            <Loader2 className="h-8 w-8 animate-spin mx-auto" />
            <p className="text-lg font-medium">Completing authorization...</p>
            <p className="text-sm text-muted-foreground">
              Please wait while we connect the MCP server
            </p>
          </>
        )}

        {callbackMutation.isSuccess && (
          <>
            <div className="h-8 w-8 rounded-full bg-green-100 dark:bg-green-900 flex items-center justify-center mx-auto">
              <svg
                aria-hidden="true"
                className="h-5 w-5 text-green-600 dark:text-green-200"
                fill="none"
                strokeLinecap="round"
                strokeLinejoin="round"
                strokeWidth="2"
                viewBox="0 0 24 24"
                stroke="currentColor"
              >
                <path d="M5 13l4 4L19 7" />
              </svg>
            </div>
            <p className="text-lg font-medium text-green-600 dark:text-green-200">
              Authorization successful!
            </p>
            <p className="text-sm text-muted-foreground">
              {reported ? CLOSE_WINDOW : reported === false && "Redirecting..."}
            </p>
          </>
        )}

        {(callbackMutation.isError ||
          search.error ||
          !search.code ||
          !search.state) && (
          <>
            <div className="h-8 w-8 rounded-full bg-red-100 dark:bg-red-900 flex items-center justify-center mx-auto">
              <svg
                aria-hidden="true"
                className="h-5 w-5 text-red-600 dark:text-red-200"
                fill="none"
                strokeLinecap="round"
                strokeLinejoin="round"
                strokeWidth="2"
                viewBox="0 0 24 24"
                stroke="currentColor"
              >
                <path d="M6 18L18 6M6 6l12 12" />
              </svg>
            </div>
            <p className="text-lg font-medium text-red-600 dark:text-red-200">
              Authorization failed
            </p>
            <p className="text-sm text-muted-foreground">
              {callbackMutation.error
                ? callbackErrorMessage(callbackMutation.error)
                : MCP_SIGN_IN_DIDNT_FINISH}
            </p>
            <p className="text-sm text-muted-foreground">
              {reported ? (
                CLOSE_WINDOW
              ) : reported === null ? null : isSignedOut(
                  callbackMutation.error,
                ) ? (
                <Link
                  to="/login"
                  search={{ redirect: "/credentials" }}
                  className="underline underline-offset-4"
                >
                  Sign in
                </Link>
              ) : (
                "Redirecting..."
              )}
            </p>
          </>
        )}
      </div>
    </div>
  )
}
