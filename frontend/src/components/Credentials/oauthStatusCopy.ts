/**
 * User-visible copy for an OAuth credential's authorization state, in one
 * place: the credentials grid, the agent's Credentials tab and the credential
 * detail page's Authorization card all read the same words for the same state
 * (§2 "The same entity, before and after").
 *
 * The state is the server's ``oauth_status`` (``CredentialPublic``) or the
 * OAuth metadata ``status``. It is set for Google OAuth types and
 * ``oauth2_app`` only; ``ready`` is the healthy state and gets no badge on a
 * row (§2 Absent facts) — its label is used by the detail page's status dot.
 */

import type { RowStatusTone } from "@/components/Common/ListRow"

export type OAuthStatus =
  | "pending_authorization"
  | "ready"
  | "reauth_required"
  | "app_disabled"

export interface OAuthStatusCopy {
  /** Short label: the badge text and the status dot's label. */
  label: string
  /** Tone of the status dot; the badge maps `error` to destructive. */
  tone: RowStatusTone
  /** One sentence: what is wrong and what to do — the badge's tooltip. */
  sentence: string
}

export const OAUTH_STATUS_COPY: Record<OAuthStatus, OAuthStatusCopy> = {
  ready: {
    label: "Connected",
    tone: "on",
    sentence: "The account is connected.",
  },
  pending_authorization: {
    label: "Not connected",
    tone: "warning",
    sentence: "Open the credential and connect the account.",
  },
  reauth_required: {
    label: "Reconnect required",
    tone: "warning",
    sentence:
      "Access expired or was revoked. Open the credential and reconnect.",
  },
  app_disabled: {
    label: "App disabled",
    tone: "error",
    sentence: "An administrator disabled this OAuth application.",
  },
}

const KNOWN = new Set<string>(Object.keys(OAUTH_STATUS_COPY))

function isOAuthStatus(value: string): value is OAuthStatus {
  return KNOWN.has(value)
}

/** The copy for a wire value, or `undefined` for null / unknown values. */
export function oauthStatusCopy(
  status: string | null | undefined,
): OAuthStatusCopy | undefined {
  if (!status || !isOAuthStatus(status)) return undefined
  return OAUTH_STATUS_COPY[status]
}

/**
 * True when a row should carry the OAuth badge: a known state other than
 * `ready`. Such a row shows this badge *instead of* the generic incomplete
 * flag / "Setup needed" badge, so it carries one signal, not two.
 */
export function hasOAuthProblem(status: string | null | undefined): boolean {
  return status !== "ready" && oauthStatusCopy(status) !== undefined
}
