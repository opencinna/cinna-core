import { useMutation, useQueryClient } from "@tanstack/react-query"
import { FolderGit2 } from "lucide-react"
import { useRef, useState } from "react"

import { type GitHubStatusPublic, GithubService } from "@/client"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import { GitHubSignInStep } from "@/components/GitHub/GitHubSignInStep"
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
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import useCustomToast from "@/hooks/useCustomToast"
import {
  GITHUB_STATUS_QUERY_KEY,
  invalidateGitHub,
  useGitHubStatus,
} from "@/hooks/useGitHubStatus"
import { getErrorMessage } from "@/utils"
import { GitHubConnection } from "./GitHubConnection"

const GITHUB_APPS_PAGE = "github.com/settings/applications"

/**
 * S4 — GitHub, Settings › Security: the account the user's agents reach
 * repositories with, and the way to cut it off. Absent when this server has
 * no GitHub app.
 */
export function GitHubCard() {
  const queryClient = useQueryClient()
  const { showErrorToast } = useCustomToast()
  const { data: status, errorUpdateCount, error, refetch } = useGitHubStatus()
  const [confirmOpen, setConfirmOpen] = useState(false)
  const contentRef = useRef<HTMLDivElement>(null)

  const signOut = useMutation({
    mutationFn: () => GithubService.signOutOfGithub(),
    onSuccess: async () => {
      await queryClient.cancelQueries({ queryKey: GITHUB_STATUS_QUERY_KEY })
      queryClient.setQueryData<GitHubStatusPublic>(
        GITHUB_STATUS_QUERY_KEY,
        (old) =>
          old && {
            ...old,
            state: "signed_out",
            login: null,
            installations: [],
            device: null,
          },
      )
      setConfirmOpen(false)
      void invalidateGitHub(queryClient)
    },
    onError: (err) =>
      showErrorToast(getErrorMessage(err, "Couldn't sign out of GitHub")),
  })

  // A refetch resets `isError`; the failure stays on screen through it.
  if (status ? !status.enabled : !errorUpdateCount) return null

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2 min-w-0">
          <FolderGit2 className="h-5 w-5" />
          GitHub
        </CardTitle>
        <CardDescription>
          Lets your agents use the repositories their plugins need.
        </CardDescription>
      </CardHeader>
      <CardContent
        ref={contentRef}
        tabIndex={-1}
        className="space-y-4 outline-none"
      >
        {!status ? (
          <QueryErrorAlert
            error={error}
            fallback="Couldn't read your GitHub connection"
            onRetry={() => refetch()}
          />
        ) : status.state === "connected" ? (
          <GitHubConnection
            status={status}
            onSignOut={() => setConfirmOpen(true)}
          />
        ) : (
          <GitHubSignInStep reconnect={status.state === "reconnect"} />
        )}
      </CardContent>

      <AlertDialog
        open={confirmOpen}
        // Escape must not close the confirm mid-request.
        onOpenChange={(next) => {
          if (!signOut.isPending) setConfirmOpen(next)
        }}
      >
        <AlertDialogContent
          onCloseAutoFocus={(event) => {
            if (status?.state === "connected") return
            // Signed out: the row whose menu opened this is gone.
            event.preventDefault()
            contentRef.current?.focus()
          }}
        >
          <AlertDialogHeader>
            <AlertDialogTitle>Sign out of GitHub?</AlertDialogTitle>
            <AlertDialogDescription>
              Your agents lose access to your repositories. To fully revoke
              Cinna's access, go to{" "}
              <a
                href={`https://${GITHUB_APPS_PAGE}`}
                target="_blank"
                rel="noopener noreferrer"
                className="underline underline-offset-2 hover:text-foreground"
              >
                {GITHUB_APPS_PAGE}
              </a>
              .
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={signOut.isPending}>
              Cancel
            </AlertDialogCancel>
            <AlertDialogAction
              onClick={(event) => {
                event.preventDefault()
                signOut.mutate()
              }}
              disabled={signOut.isPending}
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
            >
              {signOut.isPending ? "Signing out…" : "Sign out"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </Card>
  )
}
