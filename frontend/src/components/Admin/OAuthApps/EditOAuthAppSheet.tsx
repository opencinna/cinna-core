import { useMutation, useQueryClient } from "@tanstack/react-query"
import { useEffect, useMemo, useRef, useState } from "react"

import { AdminOauthAppsService, type OAuthAppAdminPublic } from "@/client"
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
import { LoadingButton } from "@/components/ui/loading-button"
import { Separator } from "@/components/ui/separator"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetFooter,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import useCustomToast from "@/hooks/useCustomToast"
import { getErrorMessage } from "@/utils"
import { OAuthAppClientFields } from "./OAuthAppClientFields"
import { OAuthAppListingFields } from "./OAuthAppListingFields"
import { OAuthAppProviderFields } from "./OAuthAppProviderFields"
import {
  draftFromApp,
  draftSignature,
  hasErrors,
  type OAuthAppDraft,
  type OAuthAppErrors,
  toUpdateBody,
  validateClient,
  validateListing,
  validateProvider,
} from "./oauthAppDraft"
import { serverFieldErrors } from "./oauthAppErrors"
import { credentialCountLabel, invalidateOauthApps } from "./oauthAppsApi"

interface EditOAuthAppSheetProps {
  app: OAuthAppAdminPublic
  onClose: () => void
}

/**
 * The whole configuration of one OAuth application (S2b): Listing, Provider,
 * Client, with Save / Cancel and dirty tracking. The fields are the Add
 * wizard's, so create and edit cannot drift. `enabled` is not here — it is a
 * menu action. The caller mounts it per app, so the draft is seeded once.
 */
export function EditOAuthAppSheet({ app, onClose }: EditOAuthAppSheetProps) {
  const queryClient = useQueryClient()
  const { showSuccessToast, showErrorToast } = useCustomToast()
  const initial = useMemo(() => draftFromApp(app), [app])
  const [draft, setDraft] = useState<OAuthAppDraft>(initial)
  const [errors, setErrors] = useState<OAuthAppErrors>({})
  const [confirmDiscard, setConfirmDiscard] = useState(false)
  const formRef = useRef<HTMLFormElement>(null)
  // Bumped on every refused save, so the first refused field is brought into
  // view and focused even when it sits in a section scrolled out of sight.
  const [refusals, setRefusals] = useState(0)

  useEffect(() => {
    if (refusals === 0) return
    const field = formRef.current?.querySelector<HTMLElement>(
      "[aria-invalid=true]",
    )
    field?.scrollIntoView({ block: "center" })
    field?.focus({ preventScroll: true })
  }, [refusals])

  const baseline = useMemo(() => draftSignature(initial), [initial])
  const dirty = draftSignature(draft) !== baseline

  const patch = (next: Partial<OAuthAppDraft>) => {
    setDraft((prev) => ({ ...prev, ...next }))
    setErrors((prev) => {
      const cleared = { ...prev }
      for (const key of Object.keys(next)) {
        delete cleared[key as keyof OAuthAppErrors]
      }
      return cleared
    })
  }

  const mutation = useMutation({
    mutationFn: () =>
      AdminOauthAppsService.updateOauthApp({
        appId: app.id,
        requestBody: toUpdateBody(draft, initial, app.has_client_secret),
      }),
    onSuccess: (saved) => {
      showSuccessToast(`${saved.name} saved`)
      invalidateOauthApps(queryClient)
      onClose()
    },
    onError: (error) => {
      const found = serverFieldErrors(error)
      if (hasErrors(found)) {
        setErrors(found)
        setRefusals((n) => n + 1)
        return
      }
      showErrorToast(getErrorMessage(error, `Couldn't save ${app.name}`))
    },
  })
  const pending = mutation.isPending

  const requestClose = () => {
    if (pending) return
    if (dirty) setConfirmDiscard(true)
    else onClose()
  }

  const save = () => {
    const found = {
      ...validateListing(draft, "edit"),
      ...validateProvider(draft),
      ...validateClient(draft, app.has_client_secret),
    }
    setErrors(found)
    if (hasErrors(found)) setRefusals((n) => n + 1)
    else mutation.mutate()
  }

  const count = app.credential_count ?? 0

  return (
    <>
      <Sheet
        open
        onOpenChange={(open) => {
          if (!open) requestClose()
        }}
      >
        <SheetContent
          side="right"
          className="w-full sm:max-w-lg"
          onEscapeKeyDown={(e) => {
            if (pending) e.preventDefault()
          }}
          onInteractOutside={(e) => {
            if (pending) e.preventDefault()
          }}
        >
          <SheetHeader>
            <SheetTitle className="break-words">{app.name}</SheetTitle>
            <SheetDescription>
              {count > 0
                ? `Used by ${credentialCountLabel(count)}`
                : "Not used by any credential yet"}
            </SheetDescription>
          </SheetHeader>

          <form
            id="edit-oauth-app"
            ref={formRef}
            className="flex-1 overflow-y-auto px-4"
            onSubmit={(e) => {
              e.preventDefault()
              save()
            }}
          >
            <fieldset disabled={pending} className="min-w-0 space-y-5 pb-4">
              <section className="space-y-3">
                <h3 className="text-sm font-medium">Listing</h3>
                <OAuthAppListingFields
                  draft={draft}
                  onChange={patch}
                  errors={errors}
                  idPrefix="edit-oauth-app"
                  mode="edit"
                />
              </section>

              <Separator />

              <section className="space-y-3">
                <h3 className="text-sm font-medium">Provider</h3>
                <OAuthAppProviderFields
                  draft={draft}
                  onChange={patch}
                  errors={errors}
                  idPrefix="edit-oauth-app"
                  // The stored auth method is a choice already made.
                  clientTouched
                  mode="edit"
                />
              </section>

              <Separator />

              <section className="space-y-3">
                <h3 className="text-sm font-medium">Client</h3>
                <OAuthAppClientFields
                  draft={draft}
                  onChange={patch}
                  errors={errors}
                  idPrefix="edit-oauth-app"
                  redirectUri={app.redirect_uri}
                  hasStoredSecret={app.has_client_secret}
                  advancedFields="inline"
                />
              </section>
            </fieldset>
          </form>

          <SheetFooter className="flex-row justify-end border-t">
            <Button
              type="button"
              variant="outline"
              disabled={pending}
              onClick={requestClose}
            >
              Cancel
            </Button>
            <LoadingButton
              type="submit"
              form="edit-oauth-app"
              loading={pending}
              disabled={!dirty}
            >
              {pending ? "Saving…" : "Save"}
            </LoadingButton>
          </SheetFooter>
        </SheetContent>
      </Sheet>

      <AlertDialog open={confirmDiscard} onOpenChange={setConfirmDiscard}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Discard changes?</AlertDialogTitle>
            <AlertDialogDescription>
              Your edits to <em>{app.name}</em> have not been saved.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Keep editing</AlertDialogCancel>
            <AlertDialogAction
              onClick={() => {
                setConfirmDiscard(false)
                onClose()
              }}
            >
              Discard changes
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}
