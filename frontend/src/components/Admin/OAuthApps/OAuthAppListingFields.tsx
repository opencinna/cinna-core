import { Label } from "@/components/ui/label"
import { Textarea } from "@/components/ui/textarea"
import { OAuthAppMatchUrisField } from "./OAuthAppMatchUrisField"
import { OAuthAppServiceUriField } from "./OAuthAppServiceUriField"
import { FieldError, OAuthAppTextField } from "./OAuthAppTextField"
import type { OAuthAppDraft, OAuthAppErrors } from "./oauthAppDraft"

interface OAuthAppListingFieldsProps {
  draft: OAuthAppDraft
  onChange: (patch: Partial<OAuthAppDraft>) => void
  errors: OAuthAppErrors
  idPrefix: string
  mode: "create" | "edit"
}

/**
 * What users and agents see: the name users pick from, its description, the
 * API base URL, the default Service URI its credentials get, the URLs that
 * route plugin credential slots here, and the
 * agent parameters agents read. The Add wizard's step 3
 * and the Edit Sheet's Listing section.
 */
export function OAuthAppListingFields({
  draft,
  onChange,
  errors,
  idPrefix,
  mode,
}: OAuthAppListingFieldsProps) {
  const id = (name: string) => `${idPrefix}-${name}`
  return (
    <div className="grid min-w-0 gap-4">
      <OAuthAppTextField
        id={id("name")}
        label="Name"
        required
        value={draft.name}
        onChange={(name) => onChange({ name })}
        placeholder="My Company Odoo"
        error={errors.name}
        help="Users pick the application by this name."
        maxLength={255}
      />
      <div className="grid min-w-0 gap-1.5">
        <Label htmlFor={id("description")}>Description</Label>
        <Textarea
          id={id("description")}
          value={draft.description}
          onChange={(e) => onChange({ description: e.target.value })}
          placeholder="What users connect to with it"
          rows={2}
        />
      </div>
      <OAuthAppTextField
        id={id("api-base-url")}
        label="API base URL"
        value={draft.apiBaseUrl}
        onChange={(apiBaseUrl) => onChange({ apiBaseUrl })}
        placeholder="https://erp.example.com"
        error={errors.apiBaseUrl}
        help="Where agents send API calls with the granted token."
        mono
      />
      <OAuthAppServiceUriField
        draft={draft}
        onChange={onChange}
        error={errors.defaultServiceUri}
        id={id("default-service-uri")}
        mode={mode}
      />
      <OAuthAppMatchUrisField
        draft={draft}
        onChange={onChange}
        errors={errors}
        idPrefix={idPrefix}
        mode={mode}
      />
      <div className="grid min-w-0 gap-1.5">
        <Label htmlFor={id("agent-params")}>Agent parameters</Label>
        <Textarea
          id={id("agent-params")}
          value={draft.agentParams}
          onChange={(e) => onChange({ agentParams: e.target.value })}
          placeholder={'{"database": "prod"}'}
          rows={4}
          className="font-mono text-sm"
          spellCheck={false}
          aria-invalid={errors.agentParams ? true : undefined}
          aria-describedby={id("agent-params-help")}
        />
        {errors.agentParams ? (
          <FieldError
            id={id("agent-params-help")}
            message={errors.agentParams}
          />
        ) : (
          <p
            id={id("agent-params-help")}
            className="text-xs text-muted-foreground"
          >
            A JSON object. Visible to agents in plain text. Never put secrets
            here.
          </p>
        )}
      </div>
    </div>
  )
}
