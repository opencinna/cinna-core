import { apiErrorCode, apiErrorDetail } from "@/utils/apiErrorCode"
import { fieldErrorsFromValidation, type OAuthAppErrors } from "./oauthAppDraft"

/**
 * A create / update refusal said at the field that caused it: 409
 * `oauth_app_name_taken` → Name; 409 `oauth_app_service_uri_taken` → Default
 * Service URI; 422 `oauth_app_invalid` (the auth-method /
 * secret / PKCE rule) → the secret or the auth method; a 422 validation list
 * → its fields. `{}` for anything else, which the caller toasts.
 */
export function serverFieldErrors(error: unknown): OAuthAppErrors {
  const code = apiErrorCode(error)
  const message = apiErrorDetail(error)?.message
  const text = typeof message === "string" ? message : undefined
  if (code === "oauth_app_name_taken") {
    return { name: "Another OAuth application already uses this name." }
  }
  if (code === "oauth_app_service_uri_taken") {
    return {
      defaultServiceUri:
        "Another OAuth application already uses this Service URI.",
    }
  }
  if (code === "oauth_app_invalid") {
    return text?.includes("secret")
      ? { clientSecret: text }
      : { authMethod: text || "This combination is not allowed." }
  }
  return fieldErrorsFromValidation(error)
}
