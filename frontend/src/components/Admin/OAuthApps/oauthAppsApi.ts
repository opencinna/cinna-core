import {
  type QueryClient,
  useIsMutating,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query"

import { AdminOauthAppsService, type OAuthAppAdminPublic } from "@/client"
import { OAUTH_APP_MATCH_KEY } from "@/components/Admin/MarketplacePlugin/PluginCinnaManifestSlotRow"
import { ENABLED_OAUTH_APPS_KEY } from "@/components/Credentials/useEnabledOauthApps"
import useCustomToast from "@/hooks/useCustomToast"
import { getErrorMessage } from "@/utils"
import { pluralize } from "@/utils/pluralize"

/** The admin registry list (S1). */
export const ADMIN_OAUTH_APPS_KEY = ["admin", "oauth-apps"] as const

type App = OAuthAppAdminPublic

/** Every admin write changes both lists. */
export function invalidateOauthApps(queryClient: QueryClient) {
  void queryClient.invalidateQueries({ queryKey: ADMIN_OAUTH_APPS_KEY })
  void queryClient.invalidateQueries({ queryKey: ENABLED_OAUTH_APPS_KEY })
  // Which app a plugin's slot resolves to (plugin page, S4).
  void queryClient.invalidateQueries({ queryKey: [OAUTH_APP_MATCH_KEY] })
}

export function useAdminOauthApps() {
  return useQuery({
    queryKey: ADMIN_OAUTH_APPS_KEY,
    queryFn: () => AdminOauthAppsService.listOauthApps(),
  })
}

/** "3 credentials" / "1 credential" / "None" — the value carries its unit. */
export function credentialCountLabel(count: number | undefined): string {
  if (!count) return "None"
  return pluralize(count, "credential", "credentials")
}

const ENABLE_KEY = ["admin", "oauth-apps", "enable"] as const
const DELETE_KEY = ["admin", "oauth-apps", "delete"] as const

function isFor(appId: string) {
  return (mutation: { state: { variables: unknown } }) =>
    (mutation.state.variables as { app?: App } | undefined)?.app?.id === appId
}

/**
 * Which write is in flight on a row, for the `⋯` slot's named spinner. Read
 * from the mutation cache by app, not from one observer's `variables`.
 */
export function useRowPending(app: App): string | null {
  const enabling = useIsMutating({
    mutationKey: ENABLE_KEY,
    predicate: isFor(app.id),
  })
  const deleting = useIsMutating({
    mutationKey: DELETE_KEY,
    predicate: isFor(app.id),
  })
  if (deleting > 0) return "Deleting…"
  if (enabling > 0) return app.enabled ? "Disabling…" : "Enabling…"
  return null
}

/** The same question outside render, for the row click. */
export function isRowPending(queryClient: QueryClient, appId: string) {
  return (
    queryClient.isMutating({
      mutationKey: ENABLE_KEY,
      predicate: isFor(appId),
    }) +
      queryClient.isMutating({
        mutationKey: DELETE_KEY,
        predicate: isFor(appId),
      }) >
    0
  )
}

/** Enable / disable — reversible, so no confirm; the toast says the effect. */
export function useSetOauthAppEnabled() {
  const queryClient = useQueryClient()
  const { showSuccessToast, showErrorToast } = useCustomToast()
  return useMutation({
    mutationKey: ENABLE_KEY,
    mutationFn: ({ app, enabled }: { app: App; enabled: boolean }) =>
      AdminOauthAppsService.updateOauthApp({
        appId: app.id,
        requestBody: { enabled },
      }),
    onSuccess: (_, { app, enabled }) => {
      const count = app.credential_count ?? 0
      if (enabled) showSuccessToast(`${app.name} enabled`)
      else if (count > 0) {
        showSuccessToast(
          `${app.name} disabled — its ${credentialCountLabel(count)} stop working until you enable it again`,
        )
      } else showSuccessToast(`${app.name} disabled`)
    },
    onError: (error, { app, enabled }) =>
      showErrorToast(
        getErrorMessage(
          error,
          enabled
            ? `Couldn't enable ${app.name}`
            : `Couldn't disable ${app.name}`,
        ),
      ),
    onSettled: () => invalidateOauthApps(queryClient),
  })
}

/**
 * Delete. Errors are left to the caller: a 409 `oauth_app_in_use` switches
 * the confirm to its in-use variant instead of toasting.
 */
export function useDeleteOauthApp() {
  const queryClient = useQueryClient()
  const { showSuccessToast } = useCustomToast()
  return useMutation({
    mutationKey: DELETE_KEY,
    mutationFn: ({ app }: { app: App }) =>
      AdminOauthAppsService.deleteOauthApp({ appId: app.id }),
    onSuccess: (_, { app }) => showSuccessToast(`${app.name} deleted`),
    onSettled: () => invalidateOauthApps(queryClient),
  })
}
