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
import { useMcpSignOut } from "@/hooks/useAgentPluginNeeds"
import useCustomToast from "@/hooks/useCustomToast"
import { getErrorMessage } from "@/utils"
import {
  MCP_SIGN_OUT_BODY,
  MCP_SIGN_OUT_FAILED,
  mcpSignOutTitle,
} from "@/utils/pluginNeeds"

/** Confirms signing out of a plugin's MCP server. */
export function McpSignOutDialog({
  agentId,
  linkId,
  server,
  open,
  onOpenChange,
}: {
  agentId: string
  linkId: string
  server: string
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const { showErrorToast } = useCustomToast()
  const signOut = useMcpSignOut(agentId, linkId, server)

  return (
    <AlertDialog
      open={open}
      // Escape must not close the confirm mid-request.
      onOpenChange={(next) => {
        if (!signOut.isPending) onOpenChange(next)
      }}
    >
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle className="break-words">
            {mcpSignOutTitle(server)}
          </AlertDialogTitle>
          <AlertDialogDescription>{MCP_SIGN_OUT_BODY}</AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel disabled={signOut.isPending}>
            Cancel
          </AlertDialogCancel>
          <AlertDialogAction
            disabled={signOut.isPending}
            className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
            onClick={(event) => {
              event.preventDefault()
              signOut.mutate(undefined, {
                onSuccess: () => onOpenChange(false),
                onError: (error) => {
                  onOpenChange(false)
                  showErrorToast(getErrorMessage(error, MCP_SIGN_OUT_FAILED))
                },
              })
            }}
          >
            {signOut.isPending ? "Signing out…" : "Sign out"}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}
