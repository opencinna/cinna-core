import { useMutation } from "@tanstack/react-query"
import { useState } from "react"

import { AdminOauthAppsService } from "@/client"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { LoadingButton } from "@/components/ui/loading-button"
import useCustomToast from "@/hooks/useCustomToast"
import { getErrorMessage } from "@/utils"
import { pluralize } from "@/utils/pluralize"
import { FieldError, OAuthAppTextField } from "./OAuthAppTextField"
import {
  applyDiscovery,
  type OAuthAppDraft,
  type OAuthAppErrors,
} from "./oauthAppDraft"

interface OAuthAppProviderFieldsProps {
  draft: OAuthAppDraft
  onChange: (patch: Partial<OAuthAppDraft>) => void
  errors: OAuthAppErrors
  idPrefix: string
  /**
   * The admin has chosen the auth method or PKCE themselves, so Prefill
   * must not overwrite them.
   */
  clientTouched: boolean
  /** Edit says a missing recorded issuer; create leaves it unsaid. */
  mode: "create" | "edit"
}

/**
 * Where the provider lives: the issuer URL (Prefill only, never stored) and
 * the issuer the provider reported (stored), the four endpoints and the
 * scopes. The Add wizard's step 1 and the Edit Sheet's
 * Provider section. Prefill fills only the endpoint fields that are still
 * empty; a failed discovery is said under the issuer field and touches
 * nothing.
 */
export function OAuthAppProviderFields({
  draft,
  onChange,
  errors,
  idPrefix,
  clientTouched,
  mode,
}: OAuthAppProviderFieldsProps) {
  const id = (name: string) => `${idPrefix}-${name}`
  const { showSuccessToast } = useCustomToast()
  const [issuerError, setIssuerError] = useState<string | undefined>()
  const [offeredScopes, setOfferedScopes] = useState<string[] | null>(null)

  const discover = useMutation({
    mutationFn: (issuerUrl: string) =>
      AdminOauthAppsService.discoverOauthApp({
        requestBody: { issuer_url: issuerUrl },
      }),
    onSuccess: (doc, issuerUrl) => {
      setIssuerError(undefined)
      setOfferedScopes(
        doc.scopes_supported?.length ? doc.scopes_supported : null,
      )
      const { patch, filled } = applyDiscovery(draft, doc, clientTouched)
      onChange(doc.issuer ? { ...patch, issuer: doc.issuer } : patch)
      const source = doc.issuer || issuerUrl
      showSuccessToast(
        filled > 0
          ? `Filled ${pluralize(filled, "field", "fields")} from ${source}`
          : `Nothing to fill from ${source} — those fields are already set`,
      )
    },
    onError: (error) =>
      setIssuerError(
        getErrorMessage(error, "Could not discover the provider metadata."),
      ),
  })

  const prefill = () => {
    const issuer = draft.issuerUrl.trim()
    if (!issuer) {
      setIssuerError("Enter the provider's issuer URL first.")
      return
    }
    discover.mutate(issuer)
  }

  const issuerMessage = issuerError || errors.issuerUrl

  return (
    <div className="grid min-w-0 gap-4">
      <div className="grid min-w-0 gap-1.5">
        <Label htmlFor={id("issuer")}>Issuer URL</Label>
        <div className="flex min-w-0 gap-2">
          <Input
            id={id("issuer")}
            value={draft.issuerUrl}
            onChange={(e) => {
              setIssuerError(undefined)
              onChange({ issuerUrl: e.target.value })
            }}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault()
                prefill()
              }
            }}
            placeholder="https://erp.example.com"
            aria-invalid={issuerMessage ? true : undefined}
            aria-describedby={id("issuer-help")}
            className="min-w-0 font-mono text-sm"
            spellCheck={false}
            autoComplete="off"
          />
          <LoadingButton
            type="button"
            variant="outline"
            loading={discover.isPending}
            onClick={prefill}
            className="shrink-0"
          >
            {discover.isPending ? "Prefilling…" : "Prefill"}
          </LoadingButton>
        </div>
        {issuerMessage ? (
          <FieldError id={id("issuer-help")} message={issuerMessage} />
        ) : (
          <p id={id("issuer-help")} className="text-xs text-muted-foreground">
            Fills the empty endpoint fields and records the issuer the provider
            reports.
          </p>
        )}
        {draft.issuer ? (
          <p className="text-xs text-muted-foreground">
            Recorded issuer:{" "}
            <span className="font-mono break-all">{draft.issuer}</span>
          </p>
        ) : (
          mode === "edit" && (
            <p className="text-xs text-muted-foreground">
              No issuer recorded. Run Prefill to record it.
            </p>
          )
        )}
      </div>
      <OAuthAppTextField
        id={id("authorization")}
        label="Authorization endpoint"
        required
        value={draft.authorizationEndpoint}
        onChange={(authorizationEndpoint) =>
          onChange({ authorizationEndpoint })
        }
        placeholder="https://erp.example.com/oauth2/authorize"
        error={errors.authorizationEndpoint}
        mono
      />
      <OAuthAppTextField
        id={id("token")}
        label="Token endpoint"
        required
        value={draft.tokenEndpoint}
        onChange={(tokenEndpoint) => onChange({ tokenEndpoint })}
        placeholder="https://erp.example.com/oauth2/token"
        error={errors.tokenEndpoint}
        mono
      />
      <OAuthAppTextField
        id={id("userinfo")}
        label="Userinfo endpoint"
        value={draft.userinfoEndpoint}
        onChange={(userinfoEndpoint) => onChange({ userinfoEndpoint })}
        placeholder="https://erp.example.com/oauth2/userinfo"
        error={errors.userinfoEndpoint}
        help="Tells users which account a credential is connected as."
        mono
      />
      <OAuthAppTextField
        id={id("revocation")}
        label="Revocation endpoint"
        value={draft.revocationEndpoint}
        onChange={(revocationEndpoint) => onChange({ revocationEndpoint })}
        placeholder="https://erp.example.com/oauth2/revoke"
        error={errors.revocationEndpoint}
        mono
      />
      <OAuthAppTextField
        id={id("scopes")}
        label="Scopes"
        value={draft.scopes}
        onChange={(scopes) => onChange({ scopes })}
        placeholder="openid profile email"
        error={errors.scopes}
        help={
          offeredScopes ? (
            <span className="block truncate">
              The provider offers: {offeredScopes.join(" ")}
            </span>
          ) : (
            "Space-separated."
          )
        }
        mono
      />
    </div>
  )
}
