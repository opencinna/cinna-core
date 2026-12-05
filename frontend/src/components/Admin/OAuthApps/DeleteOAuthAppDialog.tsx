import { useRef, useState } from "react"

import type { OAuthAppAdminPublic } from "@/client"
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Button } from "@/components/ui/button"
import { LoadingButton } from "@/components/ui/loading-button"
import useCustomToast from "@/hooks/useCustomToast"
import { getErrorMessage } from "@/utils"
import { apiErrorCode, apiErrorDetail } from "@/utils/apiErrorCode"
import { credentialCountLabel, useDeleteOauthApp } from "./oauthAppsApi"

/**
 * Confirm deleting one OAuth application (S2c). Owned by the list
 * (`deleteTarget`). An app that credentials still use cannot be deleted (FK
 * RESTRICT): that variant offers no destructive button, only Disable. A 409
 * `oauth_app_in_use` race (a credential created since the list loaded)
 * switches to that variant with the server's count.
 */
export function DeleteOAuthAppDialog({
  app,
  onClose,
  onDisable,
  onReturnFocus,
}: {
  app: OAuthAppAdminPublic
  onClose: () => void
  /** Disable instead — the reversible way to stop the credentials working. */
  onDisable: (app: OAuthAppAdminPublic) => void
  /** Where focus goes on close (the row's title, or the page after a delete). */
  onReturnFocus: (deleted: boolean) => void
}) {
  const mutation = useDeleteOauthApp()
  const { showErrorToast } = useCustomToast()
  const deletedRef = useRef(false)
  const [raceCount, setRaceCount] = useState<number | null>(null)
  const pending = mutation.isPending
  const inUse = raceCount ?? app.credential_count ?? 0

  return (
    <AlertDialog
      open
      onOpenChange={(open) => {
        if (!open && !pending) onClose()
      }}
    >
      <AlertDialogContent
        onCloseAutoFocus={(e) => {
          e.preventDefault()
          onReturnFocus(deletedRef.current)
        }}
        onEscapeKeyDown={(e) => {
          if (pending) e.preventDefault()
        }}
      >
        <AlertDialogHeader>
          <AlertDialogTitle className="break-words">
            Delete OAuth application <em>{app.name}</em>?
          </AlertDialogTitle>
          <AlertDialogDescription>
            {inUse > 0
              ? `${credentialCountLabel(inUse)} ${inUse === 1 ? "uses" : "use"} it. ${
                  app.enabled
                    ? "Delete them first, or disable the application to stop them working."
                    : "Delete them first."
                }`
              : "Users can no longer connect to it."}
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel disabled={pending}>Cancel</AlertDialogCancel>
          {inUse > 0 ? (
            app.enabled && (
              <Button
                onClick={() => {
                  onDisable(app)
                  onClose()
                }}
              >
                Disable application
              </Button>
            )
          ) : (
            <LoadingButton
              variant="destructive"
              loading={pending}
              onClick={() =>
                mutation.mutate(
                  { app },
                  {
                    onSuccess: () => {
                      deletedRef.current = true
                      onClose()
                    },
                    onError: (error) => {
                      if (apiErrorCode(error) === "oauth_app_in_use") {
                        const count = apiErrorDetail(error)?.credential_count
                        setRaceCount(typeof count === "number" ? count : 1)
                        return
                      }
                      showErrorToast(
                        getErrorMessage(error, `Couldn't delete ${app.name}`),
                      )
                    },
                  },
                )
              }
            >
              {pending ? "Deleting…" : "Delete application"}
            </LoadingButton>
          )}
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}
