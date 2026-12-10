import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { cn } from "@/lib/utils"
import { FieldError } from "./OAuthAppTextField"
import { deriveDefaultServiceUri, type OAuthAppDraft } from "./oauthAppDraft"

interface OAuthAppServiceUriFieldProps {
  draft: OAuthAppDraft
  onChange: (patch: Partial<OAuthAppDraft>) => void
  error?: string
  id: string
  mode: "create" | "edit"
}

/**
 * The reverse-domain id an app's credentials get as their Service URI. On
 * create, while `draft.defaultServiceUri` is `null`, the input shows the
 * value derived from the live draft in muted text and the body omits it (the
 * server derives it); typing freezes it, "Use derived" returns to `null`. On
 * edit it is the stored value and nothing is derived.
 */
export function OAuthAppServiceUriField({
  draft,
  onChange,
  error,
  id,
  mode,
}: OAuthAppServiceUriFieldProps) {
  const following = draft.defaultServiceUri === null
  const derived =
    mode === "create"
      ? deriveDefaultServiceUri(
          draft.issuer,
          draft.apiBaseUrl,
          draft.matchUris,
          draft.name,
        )
      : ""
  const value = draft.defaultServiceUri ?? derived
  const help =
    mode === "edit"
      ? "Credentials using the old value follow a change."
      : following
        ? "Derived from the issuer or API base URL. Edit to set your own."
        : value.trim()
          ? "Credentials created from this application get this Service URI."
          : "Empty: the derived value is used."
  const describedBy = error ? `${id}-error` : `${id}-help`

  return (
    <div className="grid min-w-0 gap-1.5">
      <Label htmlFor={id}>Default Service URI</Label>
      <Input
        id={id}
        value={value}
        onChange={(e) => onChange({ defaultServiceUri: e.target.value })}
        placeholder={derived || "com.example.api"}
        aria-invalid={error ? true : undefined}
        aria-describedby={describedBy}
        maxLength={255}
        className={cn(
          "font-mono text-sm",
          following && "text-muted-foreground",
        )}
        spellCheck={false}
        autoComplete="off"
      />
      {error ? (
        <FieldError id={`${id}-error`} message={error} />
      ) : (
        <p id={`${id}-help`} className="text-xs text-muted-foreground">
          {help}
        </p>
      )}
      {mode === "create" && !following && (
        <div>
          <Button
            type="button"
            variant="link"
            size="sm"
            className="h-auto px-0"
            onClick={() => onChange({ defaultServiceUri: null })}
          >
            Use derived
          </Button>
        </div>
      )}
    </div>
  )
}
