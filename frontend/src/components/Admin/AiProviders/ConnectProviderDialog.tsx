import { useMutation, useQueryClient } from "@tanstack/react-query"
import { Plus } from "lucide-react"
import { useEffect, useId, useMemo, useRef, useState } from "react"

import {
  AdminAiProvidersService,
  AdminLlmProvidersService,
  type AIProviderCreate,
  type AIProviderKind,
  type AIProviderType,
} from "@/client"
import type { ApiError } from "@/client/core/ApiError"
import {
  AdminConfigFieldInput,
  configFieldError,
  configPayload,
  NULL_OPTION_VALUE,
} from "@/components/Admin/AiProviders/AdminConfigFieldInput"
import {
  EMPTY_PROVISIONING_POLICY,
  ProvisioningPolicyFields,
  type ProvisioningPolicyValue,
} from "@/components/Admin/AiProviders/ProvisioningPolicyFields"
import {
  AI_PROVIDER_KINDS,
  AI_PROVIDERS_QUERY_KEY,
  type AutoProvisionConflict,
  MANAGED_CREDENTIALS_QUERY_PREFIX,
  parseAutoProvisionConflict,
  parseAvailableModels,
  stripProviderPrefix,
} from "@/components/Admin/LlmProviders/providerTypes"
import {
  adminConfigFields,
  chatOnlyMode,
  useProviderAdapters,
} from "@/components/Admin/LlmProviders/useProviderAdapters"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { LoadingButton } from "@/components/ui/loading-button"
import { Skeleton } from "@/components/ui/skeleton"
import useCustomToast from "@/hooks/useCustomToast"
import { cn } from "@/lib/utils"
import { handleError } from "@/utils"

type Step = 1 | 2 | 3

interface CreateState extends ProvisioningPolicyValue {
  name: string
  secret: string
  base_url: string
  model: string
  config: Record<string, string>
}

const EMPTY_STATE: CreateState = {
  ...EMPTY_PROVISIONING_POLICY,
  name: "",
  secret: "",
  base_url: "",
  model: "",
  config: {},
}

/**
 * Connect a key source, and say who automatically gets one.
 *
 * A three-step wizard rather than one dialog, and a **separate surface from
 * editing**, for the reason §1 gives: create and edit do not share fields.
 * Create decides `kind`, `type` and the secret, none of which `AIProviderUpdate`
 * accepts — `secret` is absent there on purpose, because replacing a key is
 * `POST /{id}/rotate-key` and a quietly-ignored `secret` would look exactly like
 * the rotation that endpoint exists to perform.
 *
 * Step 1 is the **type**, as a pill picker, because the form's shape depends on
 * it (`requires_base_url`, `requires_model`, `admin_config_schema`,
 * `supports_minting`) and §1 forbids a `<Select>` at the top of a form whose
 * fields change with it.
 *
 * The types come from `GET /admin/ai-providers/adapters`, never from a
 * client-side list: the registry is the authority, and the hardcoded map this
 * codebase still carries for other surfaces omits one of the five.
 *
 * Plain state rather than `react-hook-form` + zod, as the surface it replaces
 * also did: the key step's field list is defined at runtime by the chosen
 * adapter's `admin_config_schema`, so a static resolver would have to restate a
 * list the server had just sent. Validation is still per field and per step —
 * `Next` checks only its own step — and renders under the field it belongs to.
 */
export function ConnectProviderDialog() {
  const [isOpen, setIsOpen] = useState(false)
  const [step, setStep] = useState<Step>(1)
  const [type, setType] = useState<AIProviderType | null>(null)
  const [kind, setKind] = useState<AIProviderKind>("fixed_key")
  const [state, setState] = useState<CreateState>(EMPTY_STATE)
  const [errors, setErrors] = useState<Record<string, string>>({})
  const [conflict, setConflict] = useState<AutoProvisionConflict | null>(null)
  const fieldId = useId()

  const queryClient = useQueryClient()
  const { showSuccessToast, showErrorToast } = useCustomToast()
  const {
    adapters,
    adapterFor,
    supportsMinting,
    typeLabel,
    isPending: adaptersPending,
    isError: adaptersError,
  } = useProviderAdapters(isOpen)

  const adapter = type ? adapterFor(type) : undefined
  const isMinted = kind === "minted"
  // **One list, used by the renderer, the validator and the payload.**
  //
  // `admin_config_schema` is keyed on the *type*, not on the kind, and OpenAI —
  // the only type that can mint — declares `project_id` as required. Deriving
  // the three uses separately let a `fixed_key` OpenAI provider be validated
  // against a field it never renders: Next and Save then did nothing, forever,
  // with no message anywhere on screen. The backend permits that shape
  // (`_validate_shape` requires `project_id` only under `kind == MINTED`), so
  // the surface must too.
  const configFields = useMemo(
    () => (isMinted ? adminConfigFields(adapter) : []),
    [adapter, isMinted],
  )
  const vendor = type ? typeLabel(type) : ""
  // Offered only where the server will accept it: a type that cannot be
  // connected (MiniMax) stays in the registry for existing Providers' labels.
  const connectable = adapters.filter((entry) => entry.connectable)
  const supportsFixedKey = (candidate: AIProviderType) =>
    adapterFor(candidate)?.supports_fixed_key !== false
  const chatOnly = chatOnlyMode(adapter, kind)
  const kindReasonId = `${fieldId}-kind-reason`
  // One muted line says what this type cannot do, under the tiles.
  const kindReason = !type
    ? null
    : !supportsMinting(type)
      ? `${vendor} cannot create keys through its API, so Per-user keys are not offered.`
      : !supportsFixedKey(type) && adapter
        ? `Fixed key is not offered: ${vendor} providers create a key for each person. For one shared ${vendor} key, connect it as ${typeLabel(adapter.credential_type)}.`
        : null
  // A fixed endpoint (OpenRouter) is a fact, not a field.
  const showBaseUrl = !!adapter?.requires_base_url && !adapter.fixed_base_url
  // Whether the adapter's config carries a per-key spend limit — the one case
  // where Cinna *sets* a limit rather than only reading the project's.
  const setsKeyLimit = configFields.some((field) => field.name === "limit_usd")

  const reset = () => {
    setStep(1)
    setType(null)
    setKind("fixed_key")
    setState(EMPTY_STATE)
    setErrors({})
    setConflict(null)
    autoNameRef.current = ""
  }

  const patch = (next: Partial<CreateState>) =>
    setState((current) => ({ ...current, ...next }))

  // Choosing a type that cannot mint retracts a `minted` choice made against a
  // previous one, rather than leaving a doomed selection for the server to
  // refuse. Gated on `supports_minting` — the permanent capability — and never
  // on the retired `can_mint_now`, whose second term is "a provider of this
  // type already exists" and which is therefore false for the first OpenAI
  // provider an admin ever connects: the feature's headline scenario.
  useEffect(() => {
    if (type && isMinted && !supportsMinting(type)) setKind("fixed_key")
    // The mirror: a type that only mints (OpenRouter) selects Per-user keys.
    if (type && !isMinted && !supportsFixedKey(type) && supportsMinting(type)) {
      setKind("minted")
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [type, isMinted, adapters.length])

  // The name follows the type until the admin types their own.
  //
  // The ref is what makes "until": without it the first suggestion makes `name`
  // non-empty forever, so switching OpenAI → Anthropic afterwards ships a
  // provider still called "OpenAI keys".
  // Config fields start on the schema's stated default, where it states one
  // (§1: everything with a sensible default is pre-filled). Only blank fields
  // are seeded, so a value the admin typed survives a kind toggle.
  useEffect(() => {
    const seeded: Record<string, string> = {}
    for (const field of configFields) {
      if (field.default === undefined) continue
      seeded[field.name] =
        field.default === null ? NULL_OPTION_VALUE : String(field.default)
    }
    if (Object.keys(seeded).length === 0) return
    setState((current) => {
      const config = { ...current.config }
      for (const [name, value] of Object.entries(seeded)) {
        if ((config[name] ?? "") === "") config[name] = value
      }
      return { ...current, config }
    })
  }, [configFields])

  const autoNameRef = useRef("")
  useEffect(() => {
    if (!type) return
    const suggested = `${typeLabel(type)} keys`
    setState((current) =>
      current.name === "" || current.name === autoNameRef.current
        ? { ...current, name: suggested }
        : current,
    )
    autoNameRef.current = suggested
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [type, adapters.length])

  // The model pickers on step 3 probe with the key typed on step 2. A minted
  // provider's secret is an administration key, not a model key, so there is
  // nothing here to list models with.
  const canProbe =
    !isMinted &&
    !!type &&
    state.secret.trim() !== "" &&
    (!adapter?.requires_base_url || state.base_url.trim() !== "")
  const probeModels = () => {
    // `canProbe` already requires a type, and `probeDisabled` is derived from
    // it — but a cast would make this the one place a future caller could send
    // `null` as a vendor and get a confusing 422 back instead of a stack.
    // The probe speaks the *credential* type (what the member key is), which
    // the adapter names; the Provider type is a superset of it.
    const credentialType = adapter?.credential_type
    if (!credentialType) {
      return Promise.reject(new Error("Choose a type first."))
    }
    return AdminLlmProvidersService.testManagedAiCredentialConnection({
      requestBody: {
        type: credentialType,
        api_key: state.secret.trim(),
        base_url: state.base_url.trim() || undefined,
      },
    })
  }

  const createMutation = useMutation({
    mutationFn: (body: AIProviderCreate) =>
      AdminAiProvidersService.createAiProvider({ requestBody: body }),
    onSuccess: () => {
      showSuccessToast("Provider connected. Press Verify to check it.")
      setIsOpen(false)
      reset()
    },
    onError: (error) => {
      const detected = parseAutoProvisionConflict(error)
      if (detected) {
        setConflict(detected)
        return
      }
      handleError.call(showErrorToast, error as ApiError)
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: AI_PROVIDERS_QUERY_KEY })
      void queryClient.invalidateQueries({
        queryKey: MANAGED_CREDENTIALS_QUERY_PREFIX,
      })
    },
  })

  const validateStep = (which: Step): boolean => {
    const next: Record<string, string> = {}
    if (which === 1 && !type) next.type = "Choose a type"
    if (which === 2) {
      if (state.name.trim() === "") next.name = "Name is required"
      if (state.secret.trim() === "") {
        next.secret = isMinted
          ? "An administration key is required"
          : "An API key is required"
      }
      if (showBaseUrl && state.base_url.trim() === "") {
        next.base_url = "Base URL is required for this type"
      }
      if (adapter?.requires_model && state.model.trim() === "") {
        next.model = "Model is required for this type"
      }
      for (const field of configFields) {
        const message = configFieldError(field, state.config[field.name])
        if (message) next[`config.${field.name}`] = message
      }
    }
    setErrors(next)
    return Object.keys(next).length === 0
  }

  const goNext = () => {
    if (!validateStep(step)) return
    setStep((current) => (current === 1 ? 2 : 3))
  }

  const submit = () => {
    if (!type) return
    if (!validateStep(2)) {
      setStep(2)
      return
    }
    const availableModels = parseAvailableModels(state.available_models)
    const body: AIProviderCreate = {
      name: state.name.trim(),
      kind,
      type,
      secret: state.secret.trim(),
      // Sent only where the admin had the choice; otherwise the server applies
      // the type's own default (and refuses a value the type cannot honour).
      chat_only: chatOnly === "editable" ? state.chat_only : undefined,
      // Built from the adapter's own field names, not a hardcoded list (see
      // `configPayload`). Blank fields are left out so the server fills in
      // the adapter's defaults.
      config: isMinted
        ? configPayload(configFields, state.config, { omitEmpty: true })
        : undefined,
      base_url: showBaseUrl ? state.base_url.trim() || undefined : undefined,
      model: adapter?.requires_model
        ? state.model.trim() || undefined
        : undefined,
      auto_provision_roles: state.auto_provision_roles,
      set_as_default: state.set_as_default,
      set_user_sdk_defaults: state.set_user_sdk_defaults,
      sdk_default_modes: state.sdk_default_modes,
      default_model: stripProviderPrefix(state.default_model) || undefined,
      // Omitted when empty so an unset curation stays NULL (offer everything).
      available_models: availableModels.length ? availableModels : undefined,
      // Nothing to clear on create; blank means "not set".
      model_override_conversation:
        stripProviderPrefix(state.model_override_conversation) || undefined,
      model_override_building:
        stripProviderPrefix(state.model_override_building) || undefined,
    }
    createMutation.mutate(body)
  }

  const isSaving = createMutation.isPending
  const adaptersReady = !adaptersPending && !adaptersError

  return (
    <Dialog
      open={isOpen}
      onOpenChange={(open) => {
        setIsOpen(open)
        if (!open) reset()
      }}
    >
      <DialogTrigger asChild>
        <Button>
          <Plus className="mr-2 h-4 w-4" />
          Connect provider
        </Button>
      </DialogTrigger>
      <DialogContent className="sm:max-w-lg max-h-[90vh] overflow-y-auto">
        {/* One <form> with hidden panes, as the P6 reference does: it keeps
            typed values across steps and gives Enter a per-step meaning. */}
        <form
          onSubmit={(event) => {
            event.preventDefault()
            if (step === 3) submit()
            else goNext()
          }}
        >
          <DialogHeader>
            <p className="text-xs text-muted-foreground">
              <span
                className={
                  step === 1 ? "font-medium text-foreground" : undefined
                }
              >
                1 Source
              </span>
              {" · "}
              <span
                className={
                  step === 2 ? "font-medium text-foreground" : undefined
                }
              >
                2 Key
              </span>
              {" · "}
              <span
                className={
                  step === 3 ? "font-medium text-foreground" : undefined
                }
              >
                3 Who gets one
              </span>
            </p>
            <DialogTitle>
              {step === 1
                ? "Connect provider"
                : step === 2
                  ? "Key"
                  : "Who gets one"}
            </DialogTitle>
            <DialogDescription>
              {step === 1
                ? "A provider holds a key and the rule for handing it out. Start with the vendor it talks to."
                : step === 2
                  ? `What Cinna needs to reach ${vendor || "the vendor"}.`
                  : "Which new accounts receive this key, and how it is wired for them."}
            </DialogDescription>
          </DialogHeader>

          {/* ── Step 1 — Source ─────────────────────────────────────── */}
          <fieldset
            className="grid min-w-0 gap-4 py-4"
            hidden={step !== 1}
            disabled={isSaving}
          >
            <div className="space-y-2">
              <Label className="text-sm font-medium">
                Type <span className="text-destructive">*</span>
              </Label>
              {adaptersPending ? (
                <div className="flex flex-wrap gap-2">
                  {[0, 1, 2].map((index) => (
                    <Skeleton key={index} className="h-8 w-28 rounded-full" />
                  ))}
                </div>
              ) : adaptersError ? (
                <p className="text-sm text-destructive">
                  The type list could not be loaded, so a provider cannot be
                  connected. Refresh and try again.
                </p>
              ) : (
                <div
                  role="radiogroup"
                  aria-label="Type"
                  className="flex flex-wrap gap-2"
                >
                  {connectable.map((entry) => (
                    // biome-ignore lint/a11y/useSemanticElements: a one-of-n pill picker (§2 Choice-control ARIA); a native radio cannot carry the P4 pill skin.
                    <button
                      key={entry.type}
                      type="button"
                      role="radio"
                      onClick={() => {
                        setType(entry.type)
                        // Correct the kind in the same render, so the lone
                        // remaining tile is selected on first paint; the effect
                        // above stays as the safety net.
                        if (kind === "minted" && !supportsMinting(entry.type)) {
                          setKind("fixed_key")
                        } else if (
                          kind === "fixed_key" &&
                          !supportsFixedKey(entry.type) &&
                          supportsMinting(entry.type)
                        ) {
                          setKind("minted")
                        }
                      }}
                      aria-checked={type === entry.type}
                      className={cn(
                        "inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-sm font-medium transition-colors",
                        type === entry.type
                          ? "border-primary bg-primary text-primary-foreground"
                          : "hover:bg-muted",
                      )}
                    >
                      {entry.label}
                    </button>
                  ))}
                </div>
              )}
              <p className="text-xs text-muted-foreground">
                The vendor this provider talks to. It cannot be changed once the
                provider is connected.
              </p>
              {errors.type && (
                <p className="text-xs text-destructive">{errors.type}</p>
              )}
            </div>

            <div className="space-y-2">
              <Label className="text-sm font-medium">
                Kind <span className="text-destructive">*</span>
              </Label>
              {/* Only the kinds this type can support are offered; what the
                  type cannot do is said once, in a line under the tiles. */}
              {adaptersError ? null : !type || !adaptersReady ? (
                <p className="text-xs text-muted-foreground">
                  Choose a type first — the kinds on offer depend on what that
                  vendor can do.
                </p>
              ) : (
                <>
                  <div
                    role="radiogroup"
                    aria-label="Kind"
                    aria-describedby={kindReason ? kindReasonId : undefined}
                    className="grid gap-2"
                  >
                    {AI_PROVIDER_KINDS.filter((entry) =>
                      entry.value === "minted"
                        ? supportsMinting(type)
                        : supportsFixedKey(type),
                    ).map((entry) => (
                      // biome-ignore lint/a11y/useSemanticElements: one-of-n tiles (§2 Choice-control ARIA); a native radio cannot carry the tile skin.
                      <button
                        key={entry.value}
                        type="button"
                        role="radio"
                        aria-checked={kind === entry.value}
                        onClick={() => setKind(entry.value)}
                        className={cn(
                          "w-full rounded-md border p-3 text-left transition-colors",
                          kind === entry.value
                            ? "border-primary bg-primary/5"
                            : "hover:bg-muted/50",
                        )}
                      >
                        <span className="text-sm font-medium">
                          {entry.label}
                        </span>
                        <p className="text-xs text-muted-foreground">
                          {entry.blurb}
                        </p>
                      </button>
                    ))}
                  </div>
                  {kindReason && (
                    <p
                      id={kindReasonId}
                      className="text-xs text-muted-foreground"
                    >
                      {kindReason}
                    </p>
                  )}
                </>
              )}
            </div>
          </fieldset>

          {/* ── Step 2 — Key ────────────────────────────────────────── */}
          <fieldset
            className="grid min-w-0 gap-4 py-4"
            hidden={step !== 2}
            disabled={isSaving}
          >
            <div className="space-y-2">
              <Label htmlFor={`${fieldId}-name`}>
                Name <span className="text-destructive">*</span>
              </Label>
              <Input
                id={`${fieldId}-name`}
                value={state.name}
                onChange={(event) => patch({ name: event.target.value })}
              />
              <p className="text-xs text-muted-foreground">
                What this key source is called in the list.
              </p>
              {errors.name && (
                <p className="text-xs text-destructive">{errors.name}</p>
              )}
            </div>

            <div className="space-y-2">
              <Label htmlFor={`${fieldId}-secret`}>
                {isMinted ? "Administration key" : "API key"}{" "}
                <span className="text-destructive">*</span>
              </Label>
              <Input
                id={`${fieldId}-secret`}
                type="password"
                autoComplete="off"
                placeholder={isMinted ? "sk-admin-…" : "sk-…"}
                value={state.secret}
                onChange={(event) => patch({ secret: event.target.value })}
              />
              <p className="text-xs text-muted-foreground">
                {isMinted
                  ? "The organisation key Cinna uses to create each person's key. It is never handed to a member and never shown again after saving."
                  : "The model API key every member will hold a copy of."}
              </p>
              {errors.secret && (
                <p className="text-xs text-destructive">{errors.secret}</p>
              )}
            </div>

            {adapter?.fixed_base_url && (
              <p className="text-xs text-muted-foreground">
                Base URL:{" "}
                <span className="font-mono break-all">
                  {adapter.fixed_base_url}
                </span>
              </p>
            )}
            {showBaseUrl && (
              <div className="space-y-2">
                <Label htmlFor={`${fieldId}-base-url`}>
                  Base URL <span className="text-destructive">*</span>
                </Label>
                <Input
                  id={`${fieldId}-base-url`}
                  placeholder="https://api.example.com/v1"
                  value={state.base_url}
                  onChange={(event) => patch({ base_url: event.target.value })}
                />
                {errors.base_url && (
                  <p className="text-xs text-destructive">{errors.base_url}</p>
                )}
              </div>
            )}

            {adapter?.requires_model && (
              <div className="space-y-2">
                <Label htmlFor={`${fieldId}-model`}>
                  Model <span className="text-destructive">*</span>
                </Label>
                <Input
                  id={`${fieldId}-model`}
                  placeholder="meta-llama/Llama-3-70b"
                  value={state.model}
                  onChange={(event) => patch({ model: event.target.value })}
                />
                {errors.model && (
                  <p className="text-xs text-destructive">{errors.model}</p>
                )}
              </div>
            )}

            {isMinted && (
              <>
                {configFields.map((field) => (
                  <AdminConfigFieldInput
                    key={field.name}
                    field={field}
                    id={`${fieldId}-${field.name}`}
                    value={state.config[field.name] ?? ""}
                    onChange={(next) =>
                      patch({
                        config: { ...state.config, [field.name]: next },
                      })
                    }
                    error={errors[`config.${field.name}`]}
                  />
                ))}
                {/* §9's rule for a project-capped vendor (OpenAI): read,
                    never written — the number lives in the vendor's console.
                    Only for an adapter whose config declares no per-key
                    limit; one that does (OpenRouter) has Cinna set it, so the
                    sentence would be false there, and its field help says
                    what the limit does. */}
                {!setsKeyLimit && (
                  <p className="text-xs text-muted-foreground">
                    Cinna only ever reads the project's monthly spend limit — it
                    never sets one, and never stores a copy of it.
                  </p>
                )}
              </>
            )}
          </fieldset>

          {/* ── Step 3 — Who gets one ───────────────────────────────── */}
          <fieldset
            className="grid min-w-0 gap-4 py-4"
            hidden={step !== 3}
            disabled={isSaving}
          >
            <ProvisioningPolicyFields
              value={state}
              onChange={patch}
              idPrefix={`${fieldId}-policy`}
              type={type ?? undefined}
              vendorLabel={vendor}
              chatOnlyMode={chatOnly}
              conflict={conflict}
              probeModels={probeModels}
              probeDisabled={!canProbe || isSaving}
              disabled={isSaving}
            />
          </fieldset>

          <DialogFooter>
            {step === 1 ? (
              <Button
                type="button"
                variant="outline"
                onClick={() => setIsOpen(false)}
              >
                Cancel
              </Button>
            ) : (
              <Button
                type="button"
                variant="outline"
                disabled={isSaving}
                onClick={() => setStep(step === 3 ? 2 : 1)}
              >
                Back
              </Button>
            )}
            {step === 3 ? (
              <LoadingButton type="submit" loading={isSaving}>
                Connect provider
              </LoadingButton>
            ) : (
              <Button
                type="button"
                disabled={!adaptersReady || isSaving}
                onClick={goNext}
              >
                Next
              </Button>
            )}
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
