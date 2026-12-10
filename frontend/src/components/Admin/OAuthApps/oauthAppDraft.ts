import type {
  OAuthAppAdminPublic,
  OAuthAppCreate,
  OAuthAppDiscoverResponse,
  OAuthAppUpdate,
} from "@/client"

/**
 * The form model shared by the Add wizard (S2a) and the Edit Sheet (S2b), so
 * the two cannot drift: one draft shape, one validator per step, one mapping
 * to each wire body. Validation mirrors the server (`models/credentials/
 * oauth_app.py`: http(s) endpoints, the auth-method / secret / PKCE rule,
 * `agent_params` a JSON object of at most 4 KiB) so most refusals are said
 * beside the field instead of after the round trip.
 */

export type OAuthAuthMethod = NonNullable<
  OAuthAppCreate["token_endpoint_auth_method"]
>

/** What happens to a stored client secret on save (edit only). */
export type SecretAction = "keep" | "replace" | "remove"

export interface OAuthAppDraft {
  // provider
  /** Only feeds Prefill; never stored. */
  issuerUrl: string
  /** The issuer the provider reported at the last Prefill; stored. */
  issuer: string
  authorizationEndpoint: string
  tokenEndpoint: string
  userinfoEndpoint: string
  revocationEndpoint: string
  scopes: string
  // client
  clientId: string
  /** The secret typed in this session; never prefilled. */
  clientSecret: string
  secretAction: SecretAction
  authMethod: OAuthAuthMethod
  usePkce: boolean
  // listing
  name: string
  description: string
  apiBaseUrl: string
  /** JSON object text. */
  agentParams: string
  /**
   * The URLs that route plugin credential slots to this app. `null` = the
   * server's defaults (`[issuer, api base URL]`): untouched on create, or
   * reset on edit; both post `[]`.
   */
  matchUris: string[] | null
  /**
   * The reverse-domain id credentials of this app get as their Service URI.
   * `null` = follow the derivation (create only; the field is omitted and the
   * server derives it, clash suffix included). Edit loads the stored value.
   */
  defaultServiceUri: string | null
}

export type OAuthAppField =
  | "issuerUrl"
  | "authorizationEndpoint"
  | "tokenEndpoint"
  | "userinfoEndpoint"
  | "revocationEndpoint"
  | "scopes"
  | "clientId"
  | "clientSecret"
  | "authMethod"
  | "name"
  | "description"
  | "apiBaseUrl"
  | "agentParams"
  | "matchUris"
  | "defaultServiceUri"

export type OAuthAppErrors = Partial<Record<OAuthAppField, string>>

export type OAuthAppStep = "provider" | "client" | "listing"

/** Which wizard step / Sheet section owns a field, for server errors. */
export const FIELD_STEP: Record<OAuthAppField, OAuthAppStep> = {
  issuerUrl: "provider",
  authorizationEndpoint: "provider",
  tokenEndpoint: "provider",
  userinfoEndpoint: "provider",
  revocationEndpoint: "provider",
  scopes: "provider",
  clientId: "client",
  clientSecret: "client",
  authMethod: "client",
  name: "listing",
  description: "listing",
  apiBaseUrl: "listing",
  agentParams: "listing",
  matchUris: "listing",
  defaultServiceUri: "listing",
}

/** Wire field → draft field, for 422 validation lists. */
const WIRE_FIELD: Record<string, OAuthAppField> = {
  authorization_endpoint: "authorizationEndpoint",
  token_endpoint: "tokenEndpoint",
  userinfo_endpoint: "userinfoEndpoint",
  revocation_endpoint: "revocationEndpoint",
  scopes: "scopes",
  client_id: "clientId",
  client_secret: "clientSecret",
  token_endpoint_auth_method: "authMethod",
  use_pkce: "authMethod",
  name: "name",
  description: "description",
  api_base_url: "apiBaseUrl",
  agent_params: "agentParams",
  issuer: "issuerUrl",
  match_uris: "matchUris",
  default_service_uri: "defaultServiceUri",
}

export const AGENT_PARAMS_MAX_BYTES = 4096

/** Mirrors `MATCH_URIS_MAX_ENTRIES` in `core/service_uri.py`. */
export const MATCH_URIS_MAX_ENTRIES = 20

export const AUTH_METHOD_OPTIONS: readonly {
  value: OAuthAuthMethod
  label: string
}[] = [
  { value: "client_secret_basic", label: "Basic auth" },
  { value: "client_secret_post", label: "POST body" },
  { value: "none", label: "Public client, no secret" },
]

const CLIENT_LABEL: Record<string, string> = {
  client_secret_basic: "Basic auth",
  client_secret_post: "POST body",
  none: "Public (no secret)",
}

/** The table's Client column: "Basic auth · PKCE". */
export function clientLabel(app: OAuthAppAdminPublic): string {
  const method = Object.keys(CLIENT_LABEL).includes(
    app.token_endpoint_auth_method,
  )
    ? CLIENT_LABEL[app.token_endpoint_auth_method]
    : app.token_endpoint_auth_method
  return app.use_pkce ? `${method} · PKCE` : method
}

export function emptyDraft(): OAuthAppDraft {
  return {
    issuerUrl: "",
    issuer: "",
    authorizationEndpoint: "",
    tokenEndpoint: "",
    userinfoEndpoint: "",
    revocationEndpoint: "",
    scopes: "",
    clientId: "",
    clientSecret: "",
    secretAction: "keep",
    authMethod: "client_secret_basic",
    usePkce: true,
    name: "",
    description: "",
    apiBaseUrl: "",
    agentParams: "",
    matchUris: null,
    defaultServiceUri: null,
  }
}

function isAuthMethod(value: string): value is OAuthAuthMethod {
  return AUTH_METHOD_OPTIONS.some((option) => option.value === value)
}

export function draftFromApp(app: OAuthAppAdminPublic): OAuthAppDraft {
  const params = app.agent_params ?? {}
  return {
    issuerUrl: "",
    issuer: app.issuer || "",
    authorizationEndpoint: app.authorization_endpoint,
    tokenEndpoint: app.token_endpoint,
    userinfoEndpoint: app.userinfo_endpoint || "",
    revocationEndpoint: app.revocation_endpoint || "",
    scopes: app.scopes,
    clientId: app.client_id,
    clientSecret: "",
    secretAction: "keep",
    authMethod: isAuthMethod(app.token_endpoint_auth_method)
      ? app.token_endpoint_auth_method
      : "client_secret_basic",
    usePkce: app.use_pkce,
    name: app.name,
    description: app.description || "",
    apiBaseUrl: app.api_base_url || "",
    agentParams:
      Object.keys(params).length > 0 ? JSON.stringify(params, null, 2) : "",
    matchUris: [...(app.match_uris ?? [])],
    defaultServiceUri: app.default_service_uri,
  }
}

/**
 * Dirty tracking: the issuer URL is a helper input, not part of the app; the
 * recorded `issuer` is.
 */
export function draftSignature(draft: OAuthAppDraft): string {
  const { issuerUrl: _issuer, ...rest } = draft
  return JSON.stringify(rest)
}

/** The host of an endpoint, for the table's second line; the raw value if it does not parse. */
export function endpointHost(url: string): string {
  try {
    return new URL(url).host || url
  } catch {
    return url
  }
}

function isHttpUrl(value: string): boolean {
  try {
    const url = new URL(value.trim())
    return (url.protocol === "http:" || url.protocol === "https:") && !!url.host
  } catch {
    return false
  }
}

const URL_ERROR = "Enter an http:// or https:// URL."

function checkUrl(
  errors: OAuthAppErrors,
  field: OAuthAppField,
  value: string,
  required: boolean,
) {
  if (!value.trim()) {
    if (required) errors[field] = "Required."
    return
  }
  if (!isHttpUrl(value)) errors[field] = URL_ERROR
}

export function validateProvider(draft: OAuthAppDraft): OAuthAppErrors {
  const errors: OAuthAppErrors = {}
  checkUrl(errors, "authorizationEndpoint", draft.authorizationEndpoint, true)
  checkUrl(errors, "tokenEndpoint", draft.tokenEndpoint, true)
  checkUrl(errors, "userinfoEndpoint", draft.userinfoEndpoint, false)
  checkUrl(errors, "revocationEndpoint", draft.revocationEndpoint, false)
  return errors
}

/** Will the app hold a secret after this save? */
export function willHaveSecret(
  draft: OAuthAppDraft,
  hasStoredSecret: boolean,
): boolean {
  if (draft.authMethod === "none") return false
  if (draft.secretAction === "remove") return false
  if (draft.clientSecret) return true
  return hasStoredSecret && draft.secretAction === "keep"
}

/** The client step; mirrors `auth_method_rule_violation` (D-10). */
export function validateClient(
  draft: OAuthAppDraft,
  hasStoredSecret = false,
): OAuthAppErrors {
  const errors: OAuthAppErrors = {}
  if (!draft.clientId.trim()) errors.clientId = "Required."
  else if (draft.clientId.length > 512)
    errors.clientId = "At most 512 characters."
  if (draft.authMethod !== "none" && !willHaveSecret(draft, hasStoredSecret)) {
    errors.clientSecret =
      "This token auth method needs a client secret. Enter one, or choose a public client under Advanced."
  }
  return errors
}

/** Parse the agent parameters text; `{}` when empty. */
export function parseAgentParams(
  text: string,
): { value: Record<string, unknown> } | { error: string } {
  if (!text.trim()) return { value: {} }
  let parsed: unknown
  try {
    parsed = JSON.parse(text)
  } catch {
    return { error: "Not valid JSON." }
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    return { error: 'Enter a JSON object, e.g. {"database": "prod"}.' }
  }
  const bytes = new TextEncoder().encode(JSON.stringify(parsed)).length
  if (bytes > AGENT_PARAMS_MAX_BYTES) {
    return { error: "At most 4 KiB." }
  }
  return { value: parsed as Record<string, unknown> }
}

export function validateListing(
  draft: OAuthAppDraft,
  mode: "create" | "edit",
): OAuthAppErrors {
  const errors: OAuthAppErrors = {}
  if (!draft.name.trim()) errors.name = "Required."
  else if (draft.name.trim().length > 255)
    errors.name = "At most 255 characters."
  checkUrl(errors, "apiBaseUrl", draft.apiBaseUrl, false)
  const params = parseAgentParams(draft.agentParams)
  if ("error" in params) errors.agentParams = params.error
  if (matchUrisBody(draft).length > MATCH_URIS_MAX_ENTRIES) {
    errors.matchUris = `At most ${MATCH_URIS_MAX_ENTRIES} URLs.`
  }
  if (draft.defaultServiceUri !== null) {
    const value = normalDefaultServiceUri(draft.defaultServiceUri)
    if (!value) {
      // Create: blank = let the server derive it. Edit: the server refuses "".
      if (mode === "edit") errors.defaultServiceUri = "Required."
    } else if (
      value.length > DEFAULT_SERVICE_URI_MAX_LENGTH ||
      !DEFAULT_SERVICE_URI_RE.test(value)
    ) {
      errors.defaultServiceUri =
        "Enter a reverse-domain id such as com.example.api."
    }
  }
  return errors
}

export function hasErrors(errors: OAuthAppErrors): boolean {
  return Object.values(errors).some(Boolean)
}

const orNull = (value: string) => value.trim() || null

/** Mirrors `DEFAULT_SERVICE_URI_RE` / `_MAX_LENGTH` in `core/service_uri.py`. */
const DEFAULT_SERVICE_URI_RE = /^[a-z0-9-]+(\.[a-z0-9-]+)+$/
const DEFAULT_SERVICE_URI_MAX_LENGTH = 255

/** What the server stores for a typed value: stripped and lowercased. */
function normalDefaultServiceUri(value: string): string {
  return value.trim().toLowerCase()
}

const HOST_LABEL_RE = /^[a-z0-9-]+$/
const NON_ROUTABLE_SUFFIXES = [".local", ".internal", ".localhost"]
const IPV4_RE =
  /^(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(\.(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3}$/

/**
 * `urlsplit(value).hostname`: the netloc after `//`, without userinfo and
 * port, lowercased. A bare host gets `//` first, as on the server.
 */
function hostnameOf(uri: string): string | null {
  let value = uri.trim()
  if (!value) return null
  if (!value.includes("://")) value = `//${value}`
  const start = value.indexOf("//")
  const rest = value.slice(start + 2)
  const netloc = rest.split(/[/?#]/, 1)[0]
  const hostPort = netloc.slice(netloc.lastIndexOf("@") + 1)
  // An IPv6 literal (`[::1]`) is never usable.
  if (hostPort.startsWith("[")) return null
  const colon = hostPort.indexOf(":")
  const host = (
    colon === -1 ? hostPort : hostPort.slice(0, colon)
  ).toLowerCase()
  return host || null
}

/** Port of `usable_host` in `core/service_uri.py`. */
function usableHost(uri: string): string | null {
  const host = hostnameOf(uri)
  if (!host || IPV4_RE.test(host)) return null
  const labels = host.split(".")
  if (
    labels.length < 2 ||
    NON_ROUTABLE_SUFFIXES.some((suffix) => host.endsWith(suffix))
  ) {
    return null
  }
  if (!labels.every((label) => HOST_LABEL_RE.test(label))) return null
  return host
}

function slug(name: string): string {
  const trimDashes = (value: string) => value.replace(/^-+|-+$/g, "")
  const base = trimDashes(name.toLowerCase().replace(/[^a-z0-9-]+/g, "-"))
  return trimDashes(base.slice(0, 40)) || "app"
}

/**
 * Line-for-line port of `derive_default_service_uri` in
 * `backend/app/core/service_uri.py` (D1), for display only: the first usable
 * host of the issuer, the API base URL, then each match URL, labels reversed
 * (`https://do.showheroes.com` → `com.showheroes.do`); none → `local.<slug>`.
 * The server derives the stored value itself and may add a clash suffix.
 */
export function deriveDefaultServiceUri(
  issuer: string | null,
  apiBaseUrl: string | null,
  matchUris: string[] | null,
  name: string,
): string {
  for (const candidate of [issuer, apiBaseUrl, ...(matchUris ?? [])]) {
    if (!candidate) continue
    const host = usableHost(candidate)
    if (host !== null) return host.split(".").reverse().join(".")
  }
  return `local.${slug(name)}`
}

/** A rough normal form for display dedupe only; the server owns the rule. */
function displayKey(value: string): string {
  return value
    .trim()
    .toLowerCase()
    .replace(/^[a-z][a-z0-9+.-]*:\/\//, "")
    .replace(/\/+$/, "")
}

function dedupeUris(values: string[]): string[] {
  const seen = new Set<string>()
  const result: string[] = []
  for (const raw of values) {
    const value = raw.trim()
    const key = displayKey(value)
    if (!key || seen.has(key)) continue
    seen.add(key)
    result.push(value)
  }
  return result
}

/**
 * What the server will store for `match_uris: []`: the issuer and the API
 * base URL, empties and duplicates dropped. Display only.
 */
export function defaultMatchUris(draft: OAuthAppDraft): string[] {
  return dedupeUris([draft.issuer, draft.apiBaseUrl])
}

/** The wire value: `[]` for the defaults, else the trimmed, non-empty list. */
function matchUrisBody(draft: OAuthAppDraft): string[] {
  return draft.matchUris === null ? [] : dedupeUris(draft.matchUris)
}

function paramsOf(draft: OAuthAppDraft): Record<string, unknown> {
  const params = parseAgentParams(draft.agentParams)
  return "value" in params ? params.value : {}
}

export function toCreateBody(draft: OAuthAppDraft): OAuthAppCreate {
  const publicClient = draft.authMethod === "none"
  return {
    name: draft.name.trim(),
    description: orNull(draft.description),
    authorization_endpoint: draft.authorizationEndpoint.trim(),
    token_endpoint: draft.tokenEndpoint.trim(),
    userinfo_endpoint: orNull(draft.userinfoEndpoint),
    revocation_endpoint: orNull(draft.revocationEndpoint),
    api_base_url: orNull(draft.apiBaseUrl),
    issuer: orNull(draft.issuer),
    match_uris: matchUrisBody(draft),
    // Omitted unless the admin set one: the server derives it (D9).
    ...(draft.defaultServiceUri !== null &&
    normalDefaultServiceUri(draft.defaultServiceUri)
      ? {
          default_service_uri: normalDefaultServiceUri(draft.defaultServiceUri),
        }
      : {}),
    client_id: draft.clientId.trim(),
    client_secret: publicClient ? null : draft.clientSecret || null,
    scopes: draft.scopes.trim(),
    token_endpoint_auth_method: draft.authMethod,
    use_pkce: publicClient ? true : draft.usePkce,
    agent_params: paramsOf(draft),
  }
}

/**
 * PATCH body: only what changed. `client_secret` is omitted (unchanged),
 * `""` (remove — also when the admin switches to a public client) or the new
 * value (replace); it is never prefilled, so it is never echoed back.
 */
export function toUpdateBody(
  draft: OAuthAppDraft,
  initial: OAuthAppDraft,
  hasStoredSecret: boolean,
): OAuthAppUpdate {
  const body: OAuthAppUpdate = {}
  const text = (
    key: keyof OAuthAppUpdate,
    next: string,
    prev: string,
    nullable: boolean,
  ) => {
    if (next.trim() === prev.trim()) return
    ;(body as Record<string, unknown>)[key] = nullable
      ? orNull(next)
      : next.trim()
  }
  text("name", draft.name, initial.name, false)
  text("description", draft.description, initial.description, true)
  text(
    "authorization_endpoint",
    draft.authorizationEndpoint,
    initial.authorizationEndpoint,
    false,
  )
  text("token_endpoint", draft.tokenEndpoint, initial.tokenEndpoint, false)
  text(
    "userinfo_endpoint",
    draft.userinfoEndpoint,
    initial.userinfoEndpoint,
    true,
  )
  text(
    "revocation_endpoint",
    draft.revocationEndpoint,
    initial.revocationEndpoint,
    true,
  )
  text("api_base_url", draft.apiBaseUrl, initial.apiBaseUrl, true)
  text("issuer", draft.issuer, initial.issuer, true)
  text("client_id", draft.clientId, initial.clientId, false)
  text("scopes", draft.scopes, initial.scopes, false)

  if (draft.authMethod !== initial.authMethod) {
    body.token_endpoint_auth_method = draft.authMethod
  }
  const usePkce = draft.authMethod === "none" ? true : draft.usePkce
  if (usePkce !== initial.usePkce) body.use_pkce = usePkce

  if (draft.authMethod === "none") {
    if (hasStoredSecret) body.client_secret = ""
  } else if (draft.secretAction === "remove") {
    body.client_secret = ""
  } else if (draft.clientSecret) {
    body.client_secret = draft.clientSecret
  }

  const params = paramsOf(draft)
  if (JSON.stringify(params) !== JSON.stringify(paramsOf(initial))) {
    body.agent_params = params
  }

  // `null` (omitted) = unchanged, `[]` = reset to the defaults.
  const matchUris = matchUrisBody(draft)
  const unchanged =
    draft.matchUris === null
      ? initial.matchUris === null
      : initial.matchUris !== null &&
        JSON.stringify(matchUris) === JSON.stringify(initial.matchUris)
  if (!unchanged) body.match_uris = matchUris

  // Edit always holds a string; sent only when it changed.
  if (draft.defaultServiceUri !== null) {
    const next = normalDefaultServiceUri(draft.defaultServiceUri)
    const prev = normalDefaultServiceUri(initial.defaultServiceUri ?? "")
    if (next !== prev) body.default_service_uri = next
  }
  return body
}

/**
 * Prefill from a discovery document: fills only the endpoint fields that are
 * still empty, and suggests the auth method and PKCE only while the admin has
 * not touched them. Returns the patch and how many fields it filled.
 */
export function applyDiscovery(
  draft: OAuthAppDraft,
  doc: OAuthAppDiscoverResponse,
  clientTouched: boolean,
): { patch: Partial<OAuthAppDraft>; filled: number } {
  const patch: Partial<OAuthAppDraft> = {}
  let filled = 0
  const fill = (
    field:
      | "authorizationEndpoint"
      | "tokenEndpoint"
      | "userinfoEndpoint"
      | "revocationEndpoint",
    value: string | null | undefined,
  ) => {
    if (value && !draft[field].trim()) {
      patch[field] = value
      filled += 1
    }
  }
  fill("authorizationEndpoint", doc.authorization_endpoint)
  fill("tokenEndpoint", doc.token_endpoint)
  fill("userinfoEndpoint", doc.userinfo_endpoint)
  fill("revocationEndpoint", doc.revocation_endpoint)

  if (!clientTouched) {
    const methods = doc.token_endpoint_auth_methods_supported ?? []
    const suggested: OAuthAuthMethod | null = methods.includes(
      "client_secret_basic",
    )
      ? "client_secret_basic"
      : methods.includes("client_secret_post")
        ? "client_secret_post"
        : methods.includes("none")
          ? "none"
          : null
    if (suggested && suggested !== draft.authMethod) {
      patch.authMethod = suggested
      filled += 1
    }
    const pkce =
      suggested === "none" ||
      (doc.code_challenge_methods_supported ?? []).includes("S256")
    if (doc.code_challenge_methods_supported && pkce !== draft.usePkce) {
      patch.usePkce = pkce
      filled += 1
    }
  }
  return { patch, filled }
}

/**
 * Server 422 validation (`detail` as a list with `loc`) → per-field messages.
 * Returns `{}` for any other error shape.
 */
export function fieldErrorsFromValidation(error: unknown): OAuthAppErrors {
  const detail = (error as { body?: { detail?: unknown } } | null)?.body?.detail
  if (!Array.isArray(detail)) return {}
  const errors: OAuthAppErrors = {}
  for (const item of detail) {
    const loc = (item as { loc?: unknown[] })?.loc
    const msg = (item as { msg?: unknown })?.msg
    // A list item's error ends in its index (`match_uris.2`); the field is
    // the last string in the path.
    const wire = Array.isArray(loc)
      ? [...loc].reverse().find((part) => typeof part === "string")
      : undefined
    if (typeof wire !== "string" || typeof msg !== "string") continue
    const field = WIRE_FIELD[wire]
    if (field && !errors[field])
      errors[field] = msg.replace(/^Value error, /, "")
  }
  return errors
}

/** The first step (in wizard order) that owns one of these errors. */
export function firstStepWithError(
  errors: OAuthAppErrors,
): OAuthAppStep | null {
  const order: OAuthAppStep[] = ["provider", "client", "listing"]
  for (const step of order) {
    if (
      (Object.keys(errors) as OAuthAppField[]).some(
        (field) => errors[field] && FIELD_STEP[field] === step,
      )
    ) {
      return step
    }
  }
  return null
}
