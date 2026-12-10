import { useMutation, useQueryClient } from "@tanstack/react-query"
import { useEffect, useRef, useState } from "react"

import { AdminOauthAppsService } from "@/client"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { LoadingButton } from "@/components/ui/loading-button"
import useCustomToast from "@/hooks/useCustomToast"
import { getErrorMessage } from "@/utils"
import { OAuthAppClientFields } from "./OAuthAppClientFields"
import { OAuthAppListingFields } from "./OAuthAppListingFields"
import { OAuthAppProviderFields } from "./OAuthAppProviderFields"
import {
  emptyDraft,
  firstStepWithError,
  hasErrors,
  type OAuthAppDraft,
  type OAuthAppErrors,
  type OAuthAppStep,
  toCreateBody,
  validateClient,
  validateListing,
  validateProvider,
} from "./oauthAppDraft"
import { serverFieldErrors } from "./oauthAppErrors"
import { invalidateOauthApps } from "./oauthAppsApi"

const STEPS: readonly {
  step: OAuthAppStep
  label: string
  description: string
}[] = [
  {
    step: "provider",
    label: "1 Provider",
    description: "Where the provider lives. Prefill reads it from the issuer.",
  },
  {
    step: "client",
    label: "2 Client",
    description: "The client you registered at the provider.",
  },
  {
    step: "listing",
    label: "3 Listing",
    description: "What users pick and what agents read.",
  },
]

interface AddOAuthAppDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** From the list envelope, so it shows before any app exists. */
  redirectUri: string | undefined
}

/**
 * Register one OAuth application (S2a): Provider · Client · Listing. One form
 * with hidden step panes (the `AddMcpServerDialog` shape), so typed values
 * survive Back. The caller mounts it fresh per open (`key`), which is the
 * reset.
 */
export function AddOAuthAppDialog({
  open,
  onOpenChange,
  redirectUri,
}: AddOAuthAppDialogProps) {
  const queryClient = useQueryClient()
  const { showSuccessToast, showErrorToast } = useCustomToast()
  const [step, setStep] = useState<OAuthAppStep>("provider")
  const [draft, setDraft] = useState<OAuthAppDraft>(emptyDraft)
  const [errors, setErrors] = useState<OAuthAppErrors>({})
  const [clientTouched, setClientTouched] = useState(false)
  const panes = useRef<
    Partial<Record<OAuthAppStep, HTMLFieldSetElement | null>>
  >({})
  const firstRender = useRef(true)

  const patch = (next: Partial<OAuthAppDraft>) => {
    setDraft((prev) => ({ ...prev, ...next }))
    // A field the admin edits is no longer refused.
    setErrors((prev) => {
      const cleared = { ...prev }
      for (const key of Object.keys(next)) {
        delete cleared[key as keyof OAuthAppErrors]
      }
      return cleared
    })
  }

  // The pane that replaces the one whose Next was pressed takes focus at its
  // first control. On open, Radix focuses the first control (Issuer URL).
  useEffect(() => {
    if (firstRender.current) {
      firstRender.current = false
      return
    }
    panes.current[step]
      ?.querySelector<HTMLElement>("input, textarea, button")
      ?.focus()
  }, [step])

  const mutation = useMutation({
    mutationFn: () =>
      AdminOauthAppsService.createOauthApp({
        requestBody: toCreateBody(draft),
      }),
    onSuccess: (app) => {
      showSuccessToast(`${app.name} added`)
      invalidateOauthApps(queryClient)
      onOpenChange(false)
    },
    onError: (error) => {
      const found = serverFieldErrors(error)
      const owner = firstStepWithError(found)
      if (owner) {
        setErrors(found)
        setStep(owner)
        return
      }
      showErrorToast(getErrorMessage(error, "Couldn't add the application"))
    },
  })
  const pending = mutation.isPending

  const next = () => {
    if (step === "provider") {
      const found = validateProvider(draft)
      setErrors(found)
      if (!hasErrors(found)) setStep("client")
      return
    }
    if (step === "client") {
      const found = validateClient(draft)
      setErrors(found)
      if (!hasErrors(found)) setStep("listing")
      return
    }
    const found = validateListing(draft, "create")
    setErrors(found)
    if (!hasErrors(found)) mutation.mutate()
  }

  const back = () => {
    setErrors({})
    setStep(step === "listing" ? "client" : "provider")
  }

  const current = STEPS.find((item) => item.step === step) ?? STEPS[0]

  return (
    <Dialog
      open={open}
      onOpenChange={(nextOpen) => {
        if (!pending) onOpenChange(nextOpen)
      }}
    >
      <DialogContent
        className="max-h-[85vh] overflow-x-hidden overflow-y-auto sm:max-w-lg [&>*]:min-w-0"
        onEscapeKeyDown={(e) => {
          if (pending) e.preventDefault()
        }}
        onInteractOutside={(e) => {
          if (pending) e.preventDefault()
        }}
      >
        {/* One <form> across the steps; Enter means Next, and Add on step 3. */}
        <form
          className="grid min-w-0 gap-4"
          onSubmit={(e) => {
            e.preventDefault()
            next()
          }}
        >
          <DialogHeader>
            <p className="text-xs text-muted-foreground">
              {STEPS.map((item, index) => (
                <span key={item.step}>
                  {index > 0 && " · "}
                  <span
                    className={
                      item.step === step
                        ? "font-medium text-foreground"
                        : undefined
                    }
                    aria-current={item.step === step ? "step" : undefined}
                  >
                    {item.label}
                  </span>
                </span>
              ))}
            </p>
            <DialogTitle>Add OAuth application</DialogTitle>
            <DialogDescription>{current.description}</DialogDescription>
          </DialogHeader>

          <fieldset
            ref={(node) => {
              panes.current.provider = node
            }}
            hidden={step !== "provider"}
            disabled={pending}
            className="min-w-0"
          >
            <OAuthAppProviderFields
              draft={draft}
              onChange={patch}
              errors={errors}
              idPrefix="add-oauth-app"
              clientTouched={clientTouched}
              mode="create"
            />
          </fieldset>

          <fieldset
            ref={(node) => {
              panes.current.client = node
            }}
            hidden={step !== "client"}
            disabled={pending}
            className="min-w-0"
          >
            <OAuthAppClientFields
              draft={draft}
              onChange={patch}
              errors={errors}
              idPrefix="add-oauth-app"
              redirectUri={redirectUri}
              hasStoredSecret={false}
              onClientTouched={() => setClientTouched(true)}
              advancedFields="collapsed"
            />
          </fieldset>

          <fieldset
            ref={(node) => {
              panes.current.listing = node
            }}
            hidden={step !== "listing"}
            disabled={pending}
            className="min-w-0"
          >
            <OAuthAppListingFields
              draft={draft}
              onChange={patch}
              errors={errors}
              idPrefix="add-oauth-app"
              mode="create"
            />
          </fieldset>

          <DialogFooter>
            {step === "provider" ? (
              <Button
                type="button"
                variant="outline"
                onClick={() => onOpenChange(false)}
              >
                Cancel
              </Button>
            ) : (
              <Button
                type="button"
                variant="outline"
                disabled={pending}
                onClick={back}
              >
                Back
              </Button>
            )}
            {step === "listing" ? (
              <LoadingButton type="submit" loading={pending}>
                {pending ? "Adding…" : "Add application"}
              </LoadingButton>
            ) : (
              <Button type="submit">Next</Button>
            )}
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
