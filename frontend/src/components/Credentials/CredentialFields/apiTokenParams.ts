/**
 * Shapes and pure helpers for an `api_token` credential's `credential_data`
 * as the edit form reads and writes it (stored shape: contract C1 + plan D3).
 *
 * - `params` is stored as `[{key, value, secret}]`. A PUT replaces the whole
 *   blob, so every entry (declared and free-form) goes back on save.
 * - `declared_fields` is server-owned (written by slot prefill, stored wins on
 *   update). The form only reads it; sending it back is harmless.
 * - A declared field's value lives in the `params` entry with the same key.
 */

export interface ApiTokenParam {
  key: string
  value: string
  secret: boolean
}

export interface ApiTokenDeclaredField {
  key: string
  label: string
  required: boolean
  secret: boolean
  description?: string
  placeholder?: string
}

/** The form values the api_token form reads; matches the credential route's schema. */
export interface ApiTokenFormValues {
  name: string
  notes?: string
  service_uri?: string
  credential_data?: Record<string, unknown>
}

/** Server limit (C1): declared and free-form entries together. */
export const MAX_API_TOKEN_PARAMS = 20

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function asString(value: unknown): string {
  return typeof value === "string" ? value : ""
}

export function readParams(value: unknown): ApiTokenParam[] {
  if (!Array.isArray(value)) return []
  return value.filter(isRecord).map((entry) => ({
    key: asString(entry.key),
    value: asString(entry.value),
    secret: entry.secret === true,
  }))
}

export function readDeclaredFields(value: unknown): ApiTokenDeclaredField[] {
  if (!Array.isArray(value)) return []
  return value
    .filter(isRecord)
    .filter((entry) => asString(entry.key) !== "")
    .map((entry) => ({
      key: asString(entry.key),
      // Wire strings: an empty label arrives as "", so `||`, not `??`.
      label: asString(entry.label) || asString(entry.key),
      required: entry.required !== false,
      secret: entry.secret === true,
      description: asString(entry.description) || undefined,
      placeholder: asString(entry.placeholder) || undefined,
    }))
}

/**
 * Index of the `params` entry each declared field is bound to: the first entry
 * with its key. Every other entry is a free-form row.
 */
export function declaredParamIndexes(
  params: ApiTokenParam[],
  declared: ApiTokenDeclaredField[],
): Map<string, number> {
  const bound = new Map<string, number>()
  for (const field of declared) {
    const index = params.findIndex((p) => p.key === field.key)
    if (index !== -1) bound.set(field.key, index)
  }
  return bound
}

/**
 * Advanced auto-open rule (UI Specification S2, accepted UI-D1), evaluated
 * once on mount from the stored data: open when a non-bearer scheme was
 * chosen without a slot's declared fields, or any param is not declared.
 */
export function shouldOpenAdvanced(
  data: Record<string, unknown> | undefined,
): boolean {
  if (!data) return false
  const declared = readDeclaredFields(data.declared_fields)
  const declaredKeys = new Set(declared.map((f) => f.key))
  const scheme = asString(data.api_token_type)
  if (scheme && scheme !== "bearer" && declared.length === 0) return true
  return readParams(data.params).some(
    (p) => p.key !== "" && !declaredKeys.has(p.key),
  )
}

/**
 * Drop free-form rows left completely blank (an "Add parameter" never filled
 * in) before a save; every other row goes as typed, the server validates keys.
 */
export function withoutBlankApiTokenParams<
  T extends { credential_data?: Record<string, unknown> },
>(data: T): T {
  const credentialData = data.credential_data
  if (!credentialData || !Array.isArray(credentialData.params)) return data
  const params = readParams(credentialData.params).filter(
    (p) => p.key.trim() !== "" || p.value !== "",
  )
  return { ...data, credential_data: { ...credentialData, params } }
}

/**
 * `credential_data` for the form's defaults: every declared field gets a
 * `params` entry (empty value), so the declared inputs always bind to an entry
 * and loading the form is not an edit. Other credential types pass through.
 */
export function withDeclaredParamEntries(
  data: Record<string, unknown> | undefined,
  credentialType: string,
): Record<string, unknown> {
  const base = data ?? {}
  if (credentialType !== "api_token") return base
  const params = readParams(base.params)
  const missing = readDeclaredFields(base.declared_fields).filter(
    (field) => !params.some((p) => p.key === field.key),
  )
  if (missing.length === 0) return base
  return {
    ...base,
    params: [
      ...params,
      ...missing.map((f) => ({ key: f.key, value: "", secret: f.secret })),
    ],
  }
}
