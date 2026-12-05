import { useEffect, useRef } from "react"

import { AdvancedDisclosure } from "@/components/Common/AdvancedDisclosure"
import { CopyableValue } from "@/components/Common/CopyableValue"
import { Button } from "@/components/ui/button"
import { Label } from "@/components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Switch } from "@/components/ui/switch"
import { FieldError, OAuthAppTextField } from "./OAuthAppTextField"
import {
  AUTH_METHOD_OPTIONS,
  type OAuthAppDraft,
  type OAuthAppErrors,
  type OAuthAuthMethod,
} from "./oauthAppDraft"

interface OAuthAppClientFieldsProps {
  draft: OAuthAppDraft
  onChange: (patch: Partial<OAuthAppDraft>) => void
  errors: OAuthAppErrors
  idPrefix: string
  /** The callback URL to register at the provider. */
  redirectUri: string | undefined
  /** Edit only: the app already holds a secret (write-only, never shown). */
  hasStoredSecret: boolean
  /** The admin chose the auth method or PKCE (Prefill must not override). */
  onClientTouched?: () => void
  /**
   * `collapsed` — auth method and PKCE behind one Advanced disclosure (the
   * wizard's step 2); `inline` — every field shows (the Edit Sheet).
   */
  advancedFields: "collapsed" | "inline"
}

/**
 * The client registration: the redirect URI to register, client ID, the
 * write-only client secret, and the token auth method + PKCE. The Add
 * wizard's step 2 and the Edit Sheet's Client section. A public client has
 * no secret and always uses PKCE (D-10).
 */
export function OAuthAppClientFields({
  draft,
  onChange,
  errors,
  idPrefix,
  redirectUri,
  hasStoredSecret,
  onClientTouched,
  advancedFields,
}: OAuthAppClientFieldsProps) {
  const id = (name: string) => `${idPrefix}-${name}`
  const publicClient = draft.authMethod === "none"

  const advanced = (
    <div className="grid min-w-0 gap-4">
      <div className="grid min-w-0 gap-1.5">
        <Label htmlFor={id("auth-method")}>Token auth method</Label>
        <Select
          value={draft.authMethod}
          onValueChange={(value) => {
            onClientTouched?.()
            const authMethod = value as OAuthAuthMethod
            onChange(
              authMethod === "none"
                ? { authMethod, usePkce: true }
                : { authMethod },
            )
          }}
        >
          <SelectTrigger
            id={id("auth-method")}
            className="w-full"
            aria-invalid={errors.authMethod ? true : undefined}
            aria-describedby={id("auth-method-help")}
          >
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {AUTH_METHOD_OPTIONS.map((option) => (
              <SelectItem key={option.value} value={option.value}>
                {option.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        {errors.authMethod ? (
          <FieldError id={id("auth-method-help")} message={errors.authMethod} />
        ) : (
          <p
            id={id("auth-method-help")}
            className="text-xs text-muted-foreground"
          >
            How the client authenticates at the token endpoint.
          </p>
        )}
      </div>
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <Label htmlFor={id("pkce")} className="font-normal">
            Use PKCE
          </Label>
          <p className="text-xs text-muted-foreground">
            {publicClient
              ? "Always on for a public client."
              : "Adds a one-time code challenge to every authorization."}
          </p>
        </div>
        <Switch
          id={id("pkce")}
          checked={publicClient || draft.usePkce}
          disabled={publicClient}
          onCheckedChange={(usePkce) => {
            onClientTouched?.()
            onChange({ usePkce })
          }}
        />
      </div>
    </div>
  )

  return (
    <div className="grid min-w-0 gap-4">
      {redirectUri && (
        <div className="space-y-1">
          <CopyableValue label="Redirect URI" value={redirectUri} />
          <p className="text-xs text-muted-foreground">
            Register this at the provider.
          </p>
        </div>
      )}
      <OAuthAppTextField
        id={id("client-id")}
        label="Client ID"
        required
        value={draft.clientId}
        onChange={(clientId) => onChange({ clientId })}
        error={errors.clientId}
        maxLength={512}
        mono
      />
      {!publicClient && (
        <ClientSecretField
          draft={draft}
          onChange={onChange}
          error={errors.clientSecret}
          id={id("client-secret")}
          hasStoredSecret={hasStoredSecret}
        />
      )}
      {publicClient && hasStoredSecret && (
        <p className="text-xs text-muted-foreground">
          A public client has no secret; the stored one is removed when you
          save.
        </p>
      )}
      {advancedFields === "inline" ? (
        advanced
      ) : (
        <AdvancedDisclosure forceOpen={Boolean(errors.authMethod)}>
          {advanced}
        </AdvancedDisclosure>
      )}
    </div>
  )
}

/**
 * Write-only secret. With a stored secret: "A secret is stored" + Replace /
 * Remove (body: omit = keep, value = replace, `""` = remove). Without one: an
 * empty password input. Never prefilled.
 */
function ClientSecretField({
  draft,
  onChange,
  error,
  id,
  hasStoredSecret,
}: {
  draft: OAuthAppDraft
  onChange: (patch: Partial<OAuthAppDraft>) => void
  error?: string
  id: string
  hasStoredSecret: boolean
}) {
  // Every link here unmounts on click (Replace → input, Remove → Undo, Undo /
  // Keep → Replace), so focus moves to the control that takes its place.
  const box = useRef<HTMLDivElement>(null)
  const lastAction = useRef(draft.secretAction)
  useEffect(() => {
    if (lastAction.current === draft.secretAction) return
    lastAction.current = draft.secretAction
    const target =
      draft.secretAction === "replace"
        ? `#${CSS.escape(id)}`
        : draft.secretAction === "remove"
          ? "[data-secret-focus=undo]"
          : "[data-secret-focus=replace]"
    box.current?.querySelector<HTMLElement>(target)?.focus()
  }, [draft.secretAction, id])

  if (!hasStoredSecret || draft.secretAction === "replace") {
    return (
      <div ref={box} className="grid min-w-0 gap-1.5">
        <OAuthAppTextField
          id={id}
          label={hasStoredSecret ? "New client secret" : "Client secret"}
          type="password"
          autoComplete="new-password"
          value={draft.clientSecret}
          onChange={(clientSecret) => onChange({ clientSecret })}
          error={error}
          help="Stored encrypted; it is never shown again."
        />
        {hasStoredSecret && (
          <Button
            type="button"
            variant="link"
            size="sm"
            className="h-auto w-fit p-0"
            onClick={() => onChange({ secretAction: "keep", clientSecret: "" })}
          >
            Keep the stored secret
          </Button>
        )}
      </div>
    )
  }

  const removing = draft.secretAction === "remove"
  return (
    <div ref={box} className="grid min-w-0 gap-1.5">
      <p className="text-sm font-medium leading-none">Client secret</p>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <span
          className={
            removing ? "text-sm text-warning" : "text-sm text-muted-foreground"
          }
        >
          {removing ? "Will be removed when you save" : "A secret is stored"}
        </span>
        {removing ? (
          <Button
            type="button"
            variant="link"
            size="sm"
            className="h-auto p-0"
            data-secret-focus="undo"
            // A refused secret is found (and focused) by the Sheet's save.
            aria-invalid={error ? true : undefined}
            onClick={() => onChange({ secretAction: "keep" })}
          >
            Undo
          </Button>
        ) : (
          <>
            <Button
              type="button"
              variant="link"
              size="sm"
              className="h-auto p-0"
              data-secret-focus="replace"
              aria-invalid={error ? true : undefined}
              onClick={() =>
                onChange({ secretAction: "replace", clientSecret: "" })
              }
            >
              Replace
            </Button>
            <Button
              type="button"
              variant="link"
              size="sm"
              className="h-auto p-0"
              onClick={() => onChange({ secretAction: "remove" })}
            >
              Remove
            </Button>
          </>
        )}
      </div>
      <FieldError id={`${id}-error`} message={error} />
    </div>
  )
}
