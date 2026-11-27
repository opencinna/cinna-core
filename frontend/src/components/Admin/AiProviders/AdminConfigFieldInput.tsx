import type { AIProviderConfigInput } from "@/client"
import {
  type AdminConfigField,
  isNumericConfigField,
} from "@/components/Admin/LlmProviders/useProviderAdapters"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"

/**
 * The `Select` value standing in for a wire `null` option ("Never").
 *
 * Radix `Select` cannot hold `null` or `""` as an item value, so the null
 * option is held as this sentinel in form state and turned back into `null`
 * by `configPayload`.
 */
export const NULL_OPTION_VALUE = "__null__"

function optionLabel(option: string | null): string {
  if (option === null) return "Never"
  return option.charAt(0).toUpperCase() + option.slice(1)
}

/** Form state equality, reading the null sentinel as the empty string. */
export function sameConfigValue(a: string | undefined, b: string | undefined) {
  const norm = (value: string | undefined) =>
    value === NULL_OPTION_VALUE ? "" : (value ?? "").trim()
  return norm(a) === norm(b)
}

/** The per-field error for a value, or `undefined` when it is acceptable. */
export function configFieldError(
  field: AdminConfigField,
  raw: string | undefined,
): string | undefined {
  const value = raw === NULL_OPTION_VALUE ? "" : (raw ?? "").trim()
  if (field.required && value === "") return `${field.label} is required`
  if (
    value !== "" &&
    isNumericConfigField(field) &&
    Number.isNaN(Number(value))
  ) {
    return `${field.label} must be a number`
  }
  return undefined
}

/**
 * The config body, keyed by the schema's own field names.
 *
 * `omitEmpty` is the create wizard's mode: a blank field is left out so the
 * server fills in the adapter's default (it fills only keys the request did
 * not send). The edit sheet sends `null` for a blank field, because an update
 * replaces the config as sent.
 *
 * The double cast is deliberate: the keys come from the adapter's
 * `admin_config_schema`, and naming them in the client is what that schema
 * exists to avoid. A key the server does not declare is a 422 naming it.
 */
export function configPayload(
  fields: AdminConfigField[],
  values: Record<string, string>,
  { omitEmpty }: { omitEmpty: boolean },
): AIProviderConfigInput {
  const config: Record<string, string | number | null> = {}
  for (const field of fields) {
    const raw = values[field.name] ?? ""
    if (raw === NULL_OPTION_VALUE) {
      config[field.name] = null
      continue
    }
    const value = raw.trim()
    if (value === "") {
      if (!omitEmpty) config[field.name] = null
      continue
    }
    config[field.name] = isNumericConfigField(field) ? Number(value) : value
  }
  return config as unknown as AIProviderConfigInput
}

interface AdminConfigFieldInputProps {
  field: AdminConfigField
  id: string
  value: string
  onChange: (value: string) => void
  disabled?: boolean
  error?: string
  /**
   * Whether a blank value is the wire `null` (an existing Provider's stored
   * config) rather than "not chosen yet" (a new one). Only a `select` with a
   * `null` option reads it: blank then shows as that option.
   */
  blankIsNull?: boolean
}

/**
 * One field of an adapter's `admin_config_schema`, rendered generically:
 * `number` / `integer` as a number input, `select` over the schema's
 * `options`, anything else as text. Label, help and error come from the
 * schema and the host's error map.
 */
export function AdminConfigFieldInput({
  field,
  id,
  value,
  onChange,
  disabled,
  error,
  blankIsNull = false,
}: AdminConfigFieldInputProps) {
  const options = field.type === "select" ? (field.options ?? []) : null
  const hasNullOption = options?.includes(null) ?? false
  const selectValue =
    value === "" && blankIsNull && hasNullOption ? NULL_OPTION_VALUE : value

  return (
    <div className="space-y-2">
      <Label htmlFor={id}>
        {field.label}
        {field.required && <span className="text-destructive"> *</span>}
      </Label>
      {options ? (
        <Select
          value={selectValue || undefined}
          onValueChange={onChange}
          disabled={disabled}
        >
          <SelectTrigger id={id} className="w-full">
            <SelectValue placeholder="Choose…" />
          </SelectTrigger>
          <SelectContent>
            {options.map((option) => (
              <SelectItem
                key={option ?? NULL_OPTION_VALUE}
                value={option ?? NULL_OPTION_VALUE}
              >
                {optionLabel(option)}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      ) : (
        <Input
          id={id}
          type={isNumericConfigField(field) ? "number" : undefined}
          step={field.type === "number" ? "any" : undefined}
          inputMode={field.type === "integer" ? "numeric" : undefined}
          value={value}
          disabled={disabled}
          onChange={(event) => onChange(event.target.value)}
        />
      )}
      {field.help && (
        <p className="text-xs text-muted-foreground">{field.help}</p>
      )}
      {error && <p className="text-xs text-destructive">{error}</p>}
    </div>
  )
}
