import { useQueryClient } from "@tanstack/react-query"
import { LogOut, TriangleAlert } from "lucide-react"
import { type ReactNode, useEffect, useId, useState } from "react"

import type { PluginMcpSignInPublic, PluginNeedsMcpServer } from "@/client"
import { McpNeedRow } from "@/components/Catalog/McpNeedRow"
import { PendingSlot } from "@/components/Catalog/PendingSlot"
import { RowActionsMenu } from "@/components/Common/RowActionsMenu"
import { Button } from "@/components/ui/button"
import { DropdownMenuItem } from "@/components/ui/dropdown-menu"
import { useStartMcpSignIn } from "@/hooks/useAgentPluginNeeds"
import useCustomToast from "@/hooks/useCustomToast"
import { invalidatePluginNeeds } from "@/hooks/useGitHubStatus"
import { useIsolatedOAuthPopup } from "@/hooks/useOAuthPopup"
import { getErrorMessage } from "@/utils"
import {
  ALLOW_POPUPS,
  MCP_SIGN_IN_UNAVAILABLE,
  MCP_SIGN_IN_UNFINISHED,
  mcpOpenSignInLabel,
  mcpRowCopy,
  mcpStartedCopy,
} from "@/utils/pluginNeeds"
import { McpSignOutDialog } from "./McpSignOutDialog"

/** A started sign-in lives ten minutes on the server; leave time to use it. */
const START_LIFETIME_MS = 8 * 60 * 1000

interface FinishSetupMcpRowProps {
  agentId: string
  linkId: string
  need: PluginNeedsMcpServer
}

/**
 * One MCP server of an installed plugin. Signing in takes two clicks: the
 * first asks the server where its sign-in is, the second, with that host on
 * the row, opens it. One sign-in serves every agent of the user.
 */
export function FinishSetupMcpRow({
  agentId,
  linkId,
  need,
}: FinishSetupMcpRowProps) {
  const queryClient = useQueryClient()
  const { showErrorToast } = useCustomToast()
  const { server } = need

  const [started, setStarted] = useState<PluginMcpSignInPublic | null>(null)
  const [signOutOpen, setSignOutOpen] = useState(false)
  const metaId = useId()

  const start = useStartMcpSignIn(agentId, linkId, server)
  const popup = useIsolatedOAuthPopup({
    onEnded: async (end) => {
      if (end === "failed") showErrorToast(MCP_SIGN_IN_UNFINISHED)
      await invalidatePluginNeeds(queryClient)
    },
  })

  const wantsSignIn = need.status === "needs_sign_in" || need.status === "error"
  const offer = wantsSignIn && !start.isPending && !popup.waiting

  useEffect(() => {
    if (!started) return
    const timer = window.setTimeout(() => setStarted(null), START_LIFETIME_MS)
    return () => window.clearTimeout(timer)
  }, [started])

  const signIn = () =>
    start.mutate(undefined, {
      onSuccess: setStarted,
      onError: (error) =>
        showErrorToast(getErrorMessage(error, MCP_SIGN_IN_UNAVAILABLE)),
    })

  const openSignIn = (url: string) => {
    if (popup.open(url)) setStarted(null)
    else showErrorToast(ALLOW_POPUPS)
  }

  let action: ReactNode = null
  if (popup.waiting) {
    action = <PendingSlot label="Waiting for sign-in…" />
  } else if (start.isPending) {
    action = <PendingSlot label="Starting…" />
  } else if (offer && started) {
    action = (
      <Button
        type="button"
        size="sm"
        variant="outline"
        aria-label={mcpOpenSignInLabel(server)}
        aria-describedby={metaId}
        onClick={() => openSignIn(started.authorize_url)}
      >
        Open sign-in
      </Button>
    )
  } else if (offer) {
    const label = need.status === "error" ? "Try again" : "Sign in"
    action = (
      <Button
        type="button"
        size="sm"
        variant={need.status === "error" ? "outline" : "default"}
        aria-label={
          need.status === "error"
            ? `Try again to sign in to ${server}`
            : `Sign in to ${server}`
        }
        onClick={signIn}
      >
        {label}
      </Button>
    )
  } else if (need.status === "ready" && need.sign_in_host) {
    action = (
      <RowActionsMenu label={`the MCP server ${server}`}>
        <DropdownMenuItem
          variant="destructive"
          onSelect={() => {
            setStarted(null)
            setSignOutOpen(true)
          }}
        >
          <LogOut className="h-4 w-4" />
          Sign out
        </DropdownMenuItem>
      </RowActionsMenu>
    )
  }

  const startedNow = offer && started ? started : null
  const copy = mcpRowCopy(need, true)
  const startedCopy = startedNow ? mcpStartedCopy(startedNow) : null
  const meta = (
    <output id={metaId}>
      {startedCopy ? (
        <>
          {startedCopy.lines.map(({ before, host }) => (
            <span key={before} className="block">
              {before}
              <span className="font-medium text-foreground">{host}</span>
            </span>
          ))}
          {startedCopy.warning && (
            <span className="flex items-start gap-1 text-warning">
              <TriangleAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              <span className="block">{startedCopy.warning}</span>
            </span>
          )}
        </>
      ) : (
        copy.summary
      )}
    </output>
  )

  return (
    <>
      <McpNeedRow
        need={need}
        status={copy.status}
        summary={meta}
        // A host cut short can look like another one.
        wrapMeta={!!startedNow}
        action={action}
      />
      <McpSignOutDialog
        agentId={agentId}
        linkId={linkId}
        server={server}
        open={signOutOpen}
        onOpenChange={setSignOutOpen}
      />
    </>
  )
}
