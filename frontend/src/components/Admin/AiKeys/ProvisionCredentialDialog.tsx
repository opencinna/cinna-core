import { useMutation, useQueryClient } from "@tanstack/react-query"
import { useEffect, useRef, useState } from "react"

import {
  AdminAiProvidersService,
  type AIProviderGrantResult,
  type AIProviderPublic,
} from "@/client"
import type { ApiError } from "@/client/core/ApiError"
import type { UserAllowlistSelectedItem } from "@/components/Common/UserAllowlistPicker"
import { Badge } from "@/components/ui/badge"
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
import { cn } from "@/lib/utils"
import { handleError } from "@/utils"
import {
  AI_PROVIDERS_QUERY_KEY,
  MANAGED_CREDENTIALS_QUERY_PREFIX,
} from "../LlmProviders/providerTypes"
import { useProviderAdapters } from "../LlmProviders/useProviderAdapters"
import { AI_KEYS_QUERY_PREFIX } from "./aiKeys"
import { ProvisionPeopleStep } from "./ProvisionPeopleStep"
import { ProvisionResultsStep } from "./ProvisionResultsStep"
import { ProvisionSourceStep, provisionSentence } from "./ProvisionSourceStep"

type Step = 1 | 2 | 3

const STEPS: { step: Step; label: string }[] = [
  { step: 1, label: "1 Source" },
  { step: 2, label: "2 People" },
  { step: 3, label: "3 Keys" },
]

interface ProvisionCredentialDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** *Manually* was chosen: this dialog has closed; the host opens the form. */
  onChooseManual: () => void
}

/**
 * Provision credential: where the keys come from → who gets one → each
 * person's key, live.
 *
 * One three-step dialog, controlled by the page. *Manually* is **chained**,
 * not nested: this dialog closes and the page opens the manual create form,
 * so no dialog ever sits on another. The grant is add-only
 * (`POST /admin/ai-providers/{id}/grant`), and the membership ids it returns
 * live in this component's state only — closing the dialog forgets them, and
 * the Keys list keeps following the same rows.
 */
export function ProvisionCredentialDialog({
  open,
  onOpenChange,
  onChooseManual,
}: ProvisionCredentialDialogProps) {
  const queryClient = useQueryClient()
  const { showErrorToast } = useCustomToast()
  const { typeLabel } = useProviderAdapters(open)

  const [step, setStep] = useState<Step>(1)
  const [provider, setProvider] = useState<AIProviderPublic | null>(null)
  const [people, setPeople] = useState<UserAllowlistSelectedItem[]>([])
  const [result, setResult] = useState<AIProviderGrantResult | null>(null)
  const contentRef = useRef<HTMLDivElement>(null)

  const reset = () => {
    setStep(1)
    setProvider(null)
    setPeople([])
    setResult(null)
  }

  // Every step change unmounts the control that caused it (a tile, Back,
  // the submit button), so focus moves to the dialog itself rather than
  // falling to the document body.
  // biome-ignore lint/correctness/useExhaustiveDependencies: `step` is the trigger, not a value read inside.
  useEffect(() => {
    if (open) contentRef.current?.focus()
  }, [step, open])

  const grantMutation = useMutation({
    mutationFn: ({
      providerId,
      userIds,
    }: {
      providerId: string
      userIds: string[]
    }) =>
      AdminAiProvidersService.grantAiProvider({
        providerId,
        requestBody: { user_ids: userIds },
      }),
    onSuccess: (data) => {
      setResult(data)
      setStep(3)
    },
    onError: (error: ApiError) => handleError.call(showErrorToast, error),
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: AI_KEYS_QUERY_PREFIX })
      void queryClient.invalidateQueries({ queryKey: AI_PROVIDERS_QUERY_KEY })
      void queryClient.invalidateQueries({
        queryKey: MANAGED_CREDENTIALS_QUERY_PREFIX,
      })
    },
  })
  const granting = grantMutation.isPending

  const close = () => {
    onOpenChange(false)
    reset()
  }

  const vendor = provider ? typeLabel(provider.type) : ""
  const minted = provider?.kind === "minted"

  const title =
    step === 1 || !provider ? (
      "Provision credential"
    ) : (
      <span className="flex min-w-0 items-center gap-2">
        <span className="truncate">{provider.name}</span>
        <Badge variant="secondary" className="h-5 shrink-0">
          {vendor}
        </Badge>
      </span>
    )
  const description =
    step === 1 || !provider
      ? "Choose where the keys come from."
      : step === 2
        ? provisionSentence(provider, vendor)
        : minted
          ? "Keys are being created now. You can close this — the Keys list keeps updating."
          : "Each person now holds a copy of the shared key."

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        // Not mid-grant: the request would land with nowhere to show it.
        if (!next && granting) return
        if (next) onOpenChange(true)
        else close()
      }}
    >
      <DialogContent
        ref={contentRef}
        tabIndex={-1}
        className="sm:max-w-lg max-h-[85vh] overflow-y-auto overflow-x-hidden [&>*]:min-w-0 focus:outline-none"
        onEscapeKeyDown={(event) => granting && event.preventDefault()}
        onInteractOutside={(event) => granting && event.preventDefault()}
      >
        <DialogHeader>
          <p className="text-xs text-muted-foreground">
            {STEPS.map((entry, index) => (
              <span key={entry.step}>
                {index > 0 && " · "}
                <span
                  className={cn(
                    step === entry.step && "font-medium text-foreground",
                  )}
                >
                  {entry.label}
                </span>
              </span>
            ))}
          </p>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription className="break-words">
            {description}
          </DialogDescription>
        </DialogHeader>

        {step === 1 && (
          <ProvisionSourceStep
            enabled={open}
            typeLabel={typeLabel}
            onChooseProvider={(chosen) => {
              if (chosen.id !== provider?.id) setPeople([])
              setProvider(chosen)
              setStep(2)
            }}
            onChooseManual={() => {
              close()
              onChooseManual()
            }}
            onLeave={close}
          />
        )}
        {step === 2 && provider && (
          <ProvisionPeopleStep
            provider={provider}
            selected={people}
            onChange={setPeople}
            busy={granting}
          />
        )}
        {step === 3 && provider && result && (
          <ProvisionResultsStep
            minted={minted}
            people={people}
            result={result}
            enabled={open}
          />
        )}

        <DialogFooter>
          {step === 1 && (
            <Button type="button" variant="outline" onClick={close}>
              Cancel
            </Button>
          )}
          {step === 2 && provider && (
            <>
              <Button
                type="button"
                variant="outline"
                disabled={granting}
                onClick={() => setStep(1)}
              >
                Back
              </Button>
              <LoadingButton
                type="button"
                loading={granting}
                disabled={people.length === 0}
                onClick={() =>
                  grantMutation.mutate({
                    providerId: provider.id,
                    userIds: people.map((person) => person.userId),
                  })
                }
              >
                {minted ? "Create keys" : "Give copies"}
              </LoadingButton>
            </>
          )}
          {step === 3 && (
            <Button type="button" onClick={close}>
              Done
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
