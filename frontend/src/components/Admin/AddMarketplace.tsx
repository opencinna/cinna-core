import { zodResolver } from "@hookform/resolvers/zod"
import { useMutation, useQueryClient } from "@tanstack/react-query"
import { Plus } from "lucide-react"
import { useEffect, useState } from "react"
import { useForm } from "react-hook-form"
import { z } from "zod"

import {
  type LLMPluginMarketplaceCreate,
  LlmPluginsService,
  type MarketplaceCheckFix,
  type SSHKeyPublic,
} from "@/client"
import { AdvancedDisclosure } from "@/components/Common/AdvancedDisclosure"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog"
import {
  Form,
  FormControl,
  FormDescription,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form"
import { Input } from "@/components/ui/input"
import { LoadingButton } from "@/components/ui/loading-button"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import useCustomToast from "@/hooks/useCustomToast"
import {
  checkOutcomeOk,
  checkOutcomeProblemCount,
  type MarketplaceCheckOutcome,
  useMarketplaceCheck,
} from "@/hooks/useMarketplaceCheck"
import { handleError } from "@/utils"
import {
  MARKETPLACE_ACCESS_MODE_VALUES,
  MARKETPLACE_FORMAT_VALUES,
  MARKETPLACE_FORMATS,
  marketplaceFormatHelp,
} from "@/utils/marketplace"
import { MarketplaceAccessModeField } from "./MarketplaceAccessModeField"
import { ConnectionCheckResult } from "./MarketplaceConnection/ConnectionCheckResult"
import {
  type MarketplaceCheckValues,
  problemsNeedAdvanced,
} from "./MarketplaceConnection/connectionValues"
import { MarketplaceKeyField } from "./MarketplaceConnection/MarketplaceKeyField"
import { ProceedWithProblemsDialog } from "./MarketplaceConnection/ProceedWithProblemsDialog"

// Validates both HTTPS and SSH git URLs
const gitUrlPattern = /^(https?:\/\/.+|git@[^:]+:.+)$/

const formSchema = z.object({
  url: z.string().min(1, "Repository URL is required").regex(gitUrlPattern, {
    message: "Must be a valid git URL (HTTPS or SSH format)",
  }),
  // The tuple, not a third copy of the three strings: it is asserted equal to
  // the generated `LLMPluginMarketplaceCreate["type"]` at compile time, and an
  // unknown value is a 422 on the server rather than a silent fallback to the
  // Claude parser.
  type: z.enum(MARKETPLACE_FORMAT_VALUES),
  // Required with no default (S9): whether entries reach users on sync is a
  // decision, not something to inherit from a preselected tile.
  access_mode: z
    .enum(MARKETPLACE_ACCESS_MODE_VALUES)
    .optional()
    .transform((value, ctx) => {
      if (value === undefined) {
        ctx.addIssue({
          code: "custom",
          message: "Choose who sees this marketplace's plugins.",
        })
        return z.NEVER
      }
      return value
    }),
  // Empty = the repository's default branch (the check reports it, and the
  // create sends it so the first sync reads the branch the check read).
  git_branch: z.string().optional(),
  ssh_key_id: z.string().nullable().optional(),
})

type FormValues = z.input<typeof formSchema>
type FormData = z.output<typeof formSchema>

const AddMarketplace = () => {
  const [isOpen, setIsOpen] = useState(false)
  const queryClient = useQueryClient()
  const { showSuccessToast, showErrorToast } = useCustomToast()
  const checker = useMarketplaceCheck()
  // The key "New key…" created in this dialog (S6): its public key shows
  // under the select, and `auth_failed` reads as "not added yet".
  const [generatedKey, setGeneratedKey] = useState<SSHKeyPublic | null>(null)
  // Which footer action the running check belongs to ("Checking…" label).
  const [checkingVia, setCheckingVia] = useState<"check" | "add" | null>(null)
  const [confirmData, setConfirmData] = useState<FormData | null>(null)
  // Advanced stays open once a problem pointed into it, even after its fix
  // hides the block: the field the admin just changed must not vanish.
  const [keepAdvancedOpen, setKeepAdvancedOpen] = useState(false)

  const form = useForm<FormValues, unknown, FormData>({
    resolver: zodResolver(formSchema),
    mode: "onBlur",
    criteriaMode: "all",
    defaultValues: {
      url: "",
      type: "claude",
      access_mode: undefined,
      git_branch: "",
      ssh_key_id: null,
    },
  })

  const readCheckValues = (): MarketplaceCheckValues => {
    const v = form.getValues()
    return {
      url: v.url ?? "",
      git_branch: v.git_branch ?? "",
      ssh_key_id: v.ssh_key_id ?? null,
      type: v.type,
    }
  }
  const [url, gitBranch, sshKeyId, type] = form.watch([
    "url",
    "git_branch",
    "ssh_key_id",
    "type",
  ])
  const outcome = checker.outcomeFor({
    url: url ?? "",
    git_branch: gitBranch ?? "",
    ssh_key_id: sshKeyId ?? null,
    type,
  })
  const needsAdvanced =
    outcome !== null &&
    "result" in outcome &&
    problemsNeedAdvanced(outcome.result.problems ?? [])
  useEffect(() => {
    if (needsAdvanced) setKeepAdvancedOpen(true)
  }, [needsAdvanced])

  const mutation = useMutation({
    mutationFn: (data: LLMPluginMarketplaceCreate) =>
      LlmPluginsService.createMarketplace({ requestBody: data }),
    onSuccess: () => {
      showSuccessToast("Marketplace added. Syncing…")
      handleOpenChange(false)
    },
    onError: handleError.bind(showErrorToast),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ["marketplaces"] })
    },
  })

  function handleOpenChange(open: boolean) {
    setIsOpen(open)
    if (!open) {
      form.reset()
      checker.reset()
      setGeneratedKey(null)
      setConfirmData(null)
      setKeepAdvancedOpen(false)
    }
  }

  const runCheck = async (via: "check" | "add") => {
    setCheckingVia(via)
    try {
      return await checker.check(readCheckValues())
    } finally {
      setCheckingVia(null)
    }
  }

  const onCheckConnection = async () => {
    if (!(await form.trigger("url"))) return
    await runCheck("check")
  }

  const applyFix = async (
    field: MarketplaceCheckFix["field"],
    value: string,
  ) => {
    form.setValue(field, value, { shouldDirty: true, shouldValidate: true })
    await runCheck("check")
  }

  const create = (data: FormData, checked: MarketplaceCheckOutcome | null) => {
    const branch =
      data.git_branch?.trim() ||
      (checked && "result" in checked ? checked.result.default_branch : null)
    mutation.mutate({
      url: data.url.trim(),
      type: data.type,
      access_mode: data.access_mode,
      ...(branch ? { git_branch: branch } : {}),
      ssh_key_id: data.ssh_key_id || null,
    })
  }

  // Add checks first when the current values are unchecked; it creates only
  // on a passing check, and problems on screen take an explicit "Add anyway".
  const onSubmit = async (data: FormData) => {
    const shown = checker.outcomeFor(readCheckValues())
    if (shown) {
      if (checkOutcomeOk(shown)) create(data, shown)
      else setConfirmData(data)
      return
    }
    const result = await runCheck("add")
    if (checkOutcomeOk(result)) create(data, result)
  }

  const isChecking = checker.isChecking
  const busy = isChecking || mutation.isPending

  return (
    <Dialog open={isOpen} onOpenChange={handleOpenChange}>
      <DialogTrigger asChild>
        {/* Visible "Add", full phrase as the name: the card title names the
            noun, and the half-width header has no room for both (§2 Card
            header). */}
        <Button size="sm" className="shrink-0" aria-label="Add marketplace">
          <Plus className="mr-1 h-4 w-4" />
          Add
        </Button>
      </DialogTrigger>
      <DialogContent
        className="max-h-[85vh] overflow-y-auto overflow-x-hidden sm:max-w-lg [&>*]:min-w-0"
        // A create in flight is not abandoned by a stray Escape (§6); a
        // check is read-only and may be.
        onEscapeKeyDown={(e) => {
          if (mutation.isPending) e.preventDefault()
        }}
        onInteractOutside={(e) => {
          if (mutation.isPending) e.preventDefault()
        }}
      >
        <DialogHeader>
          <DialogTitle>Add addon marketplace</DialogTitle>
          <DialogDescription>
            Connect a Git repository of plugins or skills. The marketplace name
            and details are read from the repository itself.
          </DialogDescription>
        </DialogHeader>
        <Form {...form}>
          <form onSubmit={form.handleSubmit(onSubmit)}>
            <div className="grid gap-4 py-4">
              <FormField
                control={form.control}
                name="url"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>
                      Repository URL <span className="text-destructive">*</span>
                    </FormLabel>
                    <FormControl>
                      <Input
                        placeholder="git@github.com:user/plugins-repo.git"
                        {...field}
                      />
                    </FormControl>
                    <FormDescription>
                      Git repository URL (HTTPS or SSH format)
                    </FormDescription>
                    <FormMessage />
                  </FormItem>
                )}
              />

              <FormField
                control={form.control}
                name="type"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Format</FormLabel>
                    <Select onValueChange={field.onChange} value={field.value}>
                      <FormControl>
                        <SelectTrigger>
                          <SelectValue />
                        </SelectTrigger>
                      </FormControl>
                      <SelectContent>
                        {MARKETPLACE_FORMATS.map((format) => (
                          <SelectItem key={format.value} value={format.value}>
                            {format.label}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                    {/* The format changes what the syncer looks for and
                        nothing else on this form — which is why it is a field
                        here rather than a type picker (A7): naming the file it
                        expects is the whole difference.

                        `FormDescription` rather than a bare `<p>` so the
                        sentence is the select's `aria-describedby`: it is the
                        only thing on screen that says what the repository must
                        contain, and a reader who never sees it cannot choose. */}
                    <FormDescription className="text-xs">
                      {marketplaceFormatHelp(field.value)}
                    </FormDescription>
                    <FormMessage />
                  </FormItem>
                )}
              />

              <FormField
                control={form.control}
                name="access_mode"
                render={({ field, fieldState }) => (
                  <FormItem>
                    <FormLabel id="marketplace-access-mode-label">
                      Plugin access <span className="text-destructive">*</span>
                    </FormLabel>
                    <MarketplaceAccessModeField
                      value={field.value}
                      onChange={(mode) => {
                        field.onChange(mode)
                        void form.trigger("access_mode")
                      }}
                      labelledBy="marketplace-access-mode-label"
                      describedBy={
                        fieldState.error
                          ? "marketplace-access-mode-error"
                          : undefined
                      }
                    />
                    <FormMessage id="marketplace-access-mode-error" />
                  </FormItem>
                )}
              />

              <AdvancedDisclosure
                forceOpen={keepAdvancedOpen || generatedKey !== null}
              >
                <div className="grid gap-4">
                  <FormField
                    control={form.control}
                    name="git_branch"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel>Branch</FormLabel>
                        <FormControl>
                          <Input
                            placeholder="Default branch"
                            {...field}
                            value={field.value ?? ""}
                          />
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                  <FormField
                    control={form.control}
                    name="ssh_key_id"
                    render={({ field }) => (
                      <FormItem>
                        <MarketplaceKeyField
                          id="add-marketplace-ssh-key"
                          value={field.value ?? null}
                          onChange={field.onChange}
                          repoUrl={url ?? ""}
                          generatedKey={generatedKey}
                          onGenerated={setGeneratedKey}
                        />
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                </div>
              </AdvancedDisclosure>

              <ConnectionCheckResult
                outcome={outcome}
                isChecking={isChecking}
                newKeySelected={
                  generatedKey !== null && sshKeyId === generatedKey.id
                }
                onApplyFix={(field, value) => void applyFix(field, value)}
                onRecheck={() => void runCheck("check")}
              />
            </div>

            <DialogFooter>
              <DialogClose asChild>
                <Button
                  type="button"
                  variant="outline"
                  disabled={mutation.isPending}
                >
                  Cancel
                </Button>
              </DialogClose>
              <LoadingButton
                type="button"
                variant="outline"
                loading={checkingVia === "check"}
                disabled={busy}
                onClick={() => void onCheckConnection()}
              >
                {checkingVia === "check" ? "Checking…" : "Check connection"}
              </LoadingButton>
              <LoadingButton
                type="submit"
                loading={checkingVia === "add" || mutation.isPending}
                disabled={busy}
              >
                {checkingVia === "add"
                  ? "Checking…"
                  : mutation.isPending
                    ? "Adding…"
                    : "Add marketplace"}
              </LoadingButton>
            </DialogFooter>
          </form>
        </Form>
      </DialogContent>
      <ProceedWithProblemsDialog
        open={confirmData !== null}
        onOpenChange={(open) => {
          if (!open) setConfirmData(null)
        }}
        verb="Add"
        problemCount={outcome ? checkOutcomeProblemCount(outcome) : null}
        onConfirm={() => {
          if (confirmData) create(confirmData, outcome)
          setConfirmData(null)
        }}
      />
    </Dialog>
  )
}

export default AddMarketplace
