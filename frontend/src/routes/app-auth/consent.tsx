import { createFileRoute } from "@tanstack/react-router"
import { z } from "zod"
import { AppAuthService } from "@/client"
import {
  NativeAuthConsentPage,
  type NativeAuthRequestInfo,
} from "@/components/Auth/NativeAuthConsentPage"
import { ensureSessionValid } from "@/hooks/useAuth"
import { APP_NAME } from "@/utils"

const searchSchema = z.object({
  request: z.string(),
})

export const Route = createFileRoute("/app-auth/consent")({
  component: AppAuthConsentPage,
  validateSearch: searchSchema,
  beforeLoad: async ({ search }) => {
    const returnTo = `/app-auth/consent?request=${encodeURIComponent(search.request)}`
    await ensureSessionValid(returnTo, {
      // Signed out on a request that names its account: pre-fill /login.
      loginEmail: async () => {
        const info: NativeAuthRequestInfo =
          await AppAuthService.getAppAuthRequest({
            nonce: search.request,
          })
        return info.expected_email
      },
    })
  },
  head: () => ({
    meta: [{ title: `Authorize App - ${APP_NAME}` }],
  }),
})

function AppAuthConsentPage() {
  const { request: nonce } = Route.useSearch()
  return (
    <NativeAuthConsentPage
      nonce={nonce}
      queryKeyPrefix="app-auth-request"
      branded
      getRequest={(nonce) => AppAuthService.getAppAuthRequest({ nonce })}
      submitConsent={(nonce, action) =>
        AppAuthService.appConsent({
          requestBody: { request_nonce: nonce, action },
        })
      }
    />
  )
}
