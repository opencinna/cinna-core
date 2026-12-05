import { Plus, X } from "lucide-react"

import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { cn } from "@/lib/utils"
import { FieldError } from "./OAuthAppTextField"
import {
  defaultMatchUris,
  type OAuthAppDraft,
  type OAuthAppErrors,
} from "./oauthAppDraft"

interface OAuthAppMatchUrisFieldProps {
  draft: OAuthAppDraft
  onChange: (patch: Partial<OAuthAppDraft>) => void
  errors: OAuthAppErrors
  idPrefix: string
  mode: "create" | "edit"
}

/**
 * The URLs that route plugin credential slots to this application. While
 * `draft.matchUris` is `null` the list shows the server's defaults (issuer +
 * API base URL) in muted text and posts `[]`; the first edit, add or remove
 * freezes it into the admin's own list. Edit adds "Reset to defaults", a
 * draft change that Cancel undoes.
 */
export function OAuthAppMatchUrisField({
  draft,
  onChange,
  errors,
  idPrefix,
  mode,
}: OAuthAppMatchUrisFieldProps) {
  const id = (name: string) => `${idPrefix}-match-uris-${name}`
  const usingDefaults = draft.matchUris === null
  const values = draft.matchUris ?? defaultMatchUris(draft)
  const setList = (matchUris: string[]) => onChange({ matchUris })

  const update = (index: number, value: string) =>
    setList(values.map((item, i) => (i === index ? value : item)))
  const remove = (index: number) =>
    setList(values.filter((_, i) => i !== index))
  const add = () => {
    setList([...values, ""])
    // The new, empty input takes focus once it has rendered.
    requestAnimationFrame(() =>
      document.getElementById(id(String(values.length)))?.focus(),
    )
  }

  const caption = usingDefaults
    ? values.length > 0
      ? "Defaults, from the issuer and API base URL."
      : "No URLs. Plugin slots will never pick this application."
    : values.length === 0
      ? defaultMatchUris(draft).length > 0
        ? "No URLs. Saving restores the defaults, from the issuer and API base URL."
        : "No URLs. Plugin slots will never pick this application."
      : null

  return (
    <div className="grid min-w-0 gap-1.5">
      <Label htmlFor={values.length > 0 ? id("0") : undefined}>
        Match URLs
      </Label>
      {errors.matchUris ? (
        <FieldError id={id("help")} message={errors.matchUris} />
      ) : (
        <p id={id("help")} className="text-xs text-muted-foreground">
          Plugin credential slots whose URL starts with one of these use this
          application.
        </p>
      )}
      {values.length > 0 && (
        <ul className="grid min-w-0 gap-1.5">
          {values.map((value, index) => (
            // Keyed by position: entries are plain strings that may repeat or be empty while typed; position is their identity.
            <li key={index} className="flex min-w-0 items-center gap-1">
              <Input
                id={id(String(index))}
                value={value}
                onChange={(e) => update(index, e.target.value)}
                placeholder="https://api.example.com"
                aria-describedby={id("help")}
                aria-invalid={errors.matchUris ? true : undefined}
                className={cn(
                  "min-w-0 font-mono text-sm",
                  usingDefaults && "text-muted-foreground",
                )}
                spellCheck={false}
                autoComplete="off"
              />
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    className="h-7 w-7 shrink-0"
                    onClick={() => remove(index)}
                    aria-label={`Remove ${value.trim() || "empty URL"}`}
                  >
                    <X className="h-4 w-4" />
                  </Button>
                </TooltipTrigger>
                <TooltipContent>Remove URL</TooltipContent>
              </Tooltip>
            </li>
          ))}
        </ul>
      )}
      {caption && <p className="text-xs text-muted-foreground">{caption}</p>}
      <div className="flex flex-wrap items-center gap-2">
        <Button type="button" variant="ghost" size="sm" onClick={add}>
          <Plus className="h-4 w-4" />
          Add URL
        </Button>
        {mode === "edit" && !usingDefaults && (
          <Button
            type="button"
            variant="link"
            size="sm"
            onClick={() => onChange({ matchUris: null })}
          >
            Reset to defaults
          </Button>
        )}
      </div>
    </div>
  )
}
