import { useMutation, useQueryClient } from "@tanstack/react-query"
import { useState } from "react"

import {
  type LLMPluginMarketplacePublic,
  type LLMPluginMarketplaceUpdate,
  LlmPluginsService,
  type MarketplaceCheckFix,
  type SSHKeyPublic,
} from "@/client"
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
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { LoadingButton } from "@/components/ui/loading-button"
import useCustomToast from "@/hooks/useCustomToast"
import {
  checkOutcomeOk,
  checkOutcomeProblemCount,
  type MarketplaceCheckOutcome,
  useMarketplaceCheck,
} from "@/hooks/useMarketplaceCheck"
import { marketplaceEntriesKey } from "@/hooks/useMarketplaceSync"
import { handleError } from "@/utils"
import { ConnectionCheckResult } from "./ConnectionCheckResult"
import {
  checkValuesFromMarketplace,
  type MarketplaceCheckValues,
  normalizeCheckValues,
  sameCheckValues,
} from "./connectionValues"
import { MarketplaceKeyField } from "./MarketplaceKeyField"
import { ProceedWithProblemsDialog } from "./ProceedWithProblemsDialog"

interface MarketplaceConnectionDialogProps {
  marketplace: LLMPluginMarketplacePublic
  /** The check that found the problems (run by the Repository card). */
  initialOutcome: MarketplaceCheckOutcome
  onClose: () => void
}

/**
 * S8 — fix what a connection check found on a saved marketplace. A fix sets
 * the draft field and re-checks; only Save persists (one interaction model:
 * a form). Mounted only while open, so the draft starts from the saved row.
 */
export function MarketplaceConnectionDialog({
  marketplace,
  initialOutcome,
  onClose,
}: MarketplaceConnectionDialogProps) {
  const queryClient = useQueryClient()
  const { showSuccessToast, showErrorToast } = useCustomToast()
  const saved = checkValuesFromMarketplace(marketplace)
  const [draft, setDraft] = useState<MarketplaceCheckValues>(saved)
  const [generatedKey, setGeneratedKey] = useState<SSHKeyPublic | null>(null)
  const [checkingVia, setCheckingVia] = useState<"check" | "save" | null>(null)
  const [confirmSave, setConfirmSave] = useState(false)
  const [confirmDiscard, setConfirmDiscard] = useState(false)
  const checker = useMarketplaceCheck({
    marketplaceId: marketplace.id,
    initialOutcome,
  })

  const outcome = checker.outcomeFor(draft)
  const dirty = !sameCheckValues(draft, saved)
  const urlMissing = draft.url.trim() === ""

  const mutation = useMutation({
    mutationFn: (requestBody: LLMPluginMarketplaceUpdate) =>
      LlmPluginsService.updateMarketplace({
        marketplaceId: marketplace.id,
        requestBody,
      }),
    onSuccess: () => {
      showSuccessToast("Connection saved. Sync to read the repository again.")
      onClose()
    },
    onError: handleError.bind(showErrorToast),
    onSettled: () => {
      queryClient.invalidateQueries({
        queryKey: ["marketplace", marketplace.id],
      })
      queryClient.invalidateQueries({
        queryKey: marketplaceEntriesKey(marketplace.id),
      })
      queryClient.invalidateQueries({ queryKey: ["marketplaces"] })
    },
  })

  const runCheck = async (
    via: "check" | "save",
    values: MarketplaceCheckValues = draft,
  ) => {
    setCheckingVia(via)
    try {
      return await checker.check(values)
    } finally {
      setCheckingVia(null)
    }
  }

  const onCheckConnection = async () => {
    const result = await runCheck("check")
    if (checkOutcomeOk(result)) showSuccessToast("Connection works")
  }

  const applyFix = async (
    field: MarketplaceCheckFix["field"],
    value: string,
  ) => {
    const next = { ...draft, [field]: value }
    setDraft(next)
    const result = await runCheck("check", next)
    if (checkOutcomeOk(result)) showSuccessToast("Connection works")
  }

  // Only what changed; an emptied branch falls back to the remote default
  // the check reported, or stays as saved.
  const save = (checked: MarketplaceCheckOutcome | null) => {
    const v = normalizeCheckValues(draft)
    const body: LLMPluginMarketplaceUpdate = {}
    if (v.url !== saved.url) body.url = v.url
    const branch =
      v.git_branch ||
      (checked && "result" in checked ? checked.result.default_branch : null)
    if (branch && branch !== saved.git_branch) body.git_branch = branch
    if (v.ssh_key_id !== saved.ssh_key_id) body.ssh_key_id = v.ssh_key_id
    mutation.mutate(body)
  }

  const onSave = async () => {
    if (outcome) {
      if (checkOutcomeOk(outcome)) save(outcome)
      else setConfirmSave(true)
      return
    }
    const result = await runCheck("save")
    if (checkOutcomeOk(result)) save(result)
  }

  const requestClose = () => {
    if (mutation.isPending) return
    if (dirty) setConfirmDiscard(true)
    else onClose()
  }

  const isChecking = checker.isChecking
  const busy = isChecking || mutation.isPending

  return (
    <>
      <Dialog open onOpenChange={(open) => !open && requestClose()}>
        <DialogContent
          className="max-h-[85vh] overflow-y-auto overflow-x-hidden sm:max-w-lg [&>*]:min-w-0"
          onEscapeKeyDown={(e) => {
            if (mutation.isPending) e.preventDefault()
          }}
          onInteractOutside={(e) => {
            if (mutation.isPending) e.preventDefault()
          }}
        >
          <DialogHeader>
            <DialogTitle>Connection</DialogTitle>
            <DialogDescription className="font-mono break-all">
              {marketplace.url}
            </DialogDescription>
          </DialogHeader>
          <form
            className="grid gap-4"
            onSubmit={(e) => {
              e.preventDefault()
              if (dirty && !urlMissing && !busy) void onSave()
            }}
          >
            <div className="grid gap-2">
              <Label htmlFor="marketplace-connection-url">
                Repository URL <span className="text-destructive">*</span>
              </Label>
              <Input
                id="marketplace-connection-url"
                value={draft.url}
                onChange={(e) => setDraft({ ...draft, url: e.target.value })}
                aria-invalid={urlMissing}
              />
              {urlMissing && (
                <p className="text-sm text-destructive">
                  Repository URL is required
                </p>
              )}
            </div>
            <div className="grid gap-2">
              <Label htmlFor="marketplace-connection-branch">Branch</Label>
              <Input
                id="marketplace-connection-branch"
                placeholder="Default branch"
                value={draft.git_branch}
                onChange={(e) =>
                  setDraft({ ...draft, git_branch: e.target.value })
                }
              />
            </div>
            <MarketplaceKeyField
              id="marketplace-connection-ssh-key"
              value={draft.ssh_key_id}
              onChange={(sshKeyId) =>
                setDraft({ ...draft, ssh_key_id: sshKeyId })
              }
              repoUrl={draft.url}
              generatedKey={generatedKey}
              onGenerated={setGeneratedKey}
            />

            <ConnectionCheckResult
              outcome={outcome}
              isChecking={isChecking}
              newKeySelected={
                generatedKey !== null && draft.ssh_key_id === generatedKey.id
              }
              onApplyFix={(field, value) => void applyFix(field, value)}
              onRecheck={() => void runCheck("check")}
            />

            <DialogFooter>
              <Button
                type="button"
                variant="outline"
                disabled={mutation.isPending}
                onClick={requestClose}
              >
                Cancel
              </Button>
              <LoadingButton
                type="button"
                variant="outline"
                loading={checkingVia === "check"}
                disabled={busy || urlMissing}
                onClick={() => void onCheckConnection()}
              >
                {checkingVia === "check" ? "Checking…" : "Check connection"}
              </LoadingButton>
              <LoadingButton
                type="submit"
                loading={checkingVia === "save" || mutation.isPending}
                disabled={busy || !dirty || urlMissing}
              >
                {checkingVia === "save"
                  ? "Checking…"
                  : mutation.isPending
                    ? "Saving…"
                    : "Save"}
              </LoadingButton>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      <ProceedWithProblemsDialog
        open={confirmSave}
        onOpenChange={setConfirmSave}
        verb="Save"
        problemCount={outcome ? checkOutcomeProblemCount(outcome) : null}
        onConfirm={() => {
          setConfirmSave(false)
          save(outcome)
        }}
      />

      <AlertDialog open={confirmDiscard} onOpenChange={setConfirmDiscard}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Discard changes?</AlertDialogTitle>
            <AlertDialogDescription>
              Your edits to this marketplace's connection have not been saved.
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
