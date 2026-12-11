import { ShieldAlert } from "lucide-react"
import { useState } from "react"

import type { AgentPluginNeedsPublic } from "@/client"
import { RelativeTime } from "@/components/Common/RelativeTime"
import { Alert, AlertDescription } from "@/components/ui/alert"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Button } from "@/components/ui/button"
import { useAllowPluginSignIns } from "@/hooks/useAgentPluginNeeds"
import useCustomToast from "@/hooks/useCustomToast"
import { getErrorMessage } from "@/utils"
import { closedSignIns } from "@/utils/pluginNeeds"

/**
 * Somebody else used the agent, so it is kept from its owner's sign-ins until
 * the owner allows it again. Renders nothing while it isn't. Owner only: the
 * hosts check that.
 */
export function PluginAccessClosedNotice({
  agentId,
  needs,
}: {
  agentId: string
  needs: AgentPluginNeedsPublic
}) {
  const { showErrorToast } = useCustomToast()
  const [confirmOpen, setConfirmOpen] = useState(false)
  const allow = useAllowPluginSignIns(agentId)

  const closedAt = needs.github.closed_at
  if (!closedAt) return null

  return (
    <>
      <Alert className="[&>svg]:text-warning">
        <ShieldAlert />
        <AlertDescription>
          <p>
            Someone other than you used this agent{" "}
            <RelativeTime timestamp={closedAt} />, so it can't use your{" "}
            {closedSignIns(needs.plugins)} for now.
          </p>
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="mt-1 text-foreground"
            onClick={() => setConfirmOpen(true)}
          >
            Allow it again
          </Button>
        </AlertDescription>
      </Alert>

      <AlertDialog
        open={confirmOpen}
        // Escape must not close the confirm mid-request.
        onOpenChange={(next) => {
          if (!allow.isPending) setConfirmOpen(next)
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Allow this agent again?</AlertDialogTitle>
            <AlertDialogDescription>
              Files they left behind can act in your next chat, with your
              access. Allow it only if you trust what they did. It closes again
              the next time someone else uses the agent.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={allow.isPending}>
              Cancel
            </AlertDialogCancel>
            <AlertDialogAction
              disabled={allow.isPending}
              onClick={(event) => {
                event.preventDefault()
                allow.mutate(undefined, {
                  onSuccess: () => setConfirmOpen(false),
                  onError: (error) => {
                    setConfirmOpen(false)
                    showErrorToast(
                      getErrorMessage(error, "Couldn't allow the agent again"),
                    )
                  },
                })
              }}
            >
              {allow.isPending ? "Allowing…" : "Allow it again"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}
