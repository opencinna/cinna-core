import { useQuery } from "@tanstack/react-query"

import { OauthAppsService } from "@/client"

/**
 * The OAuth applications a signed-in user may connect a credential to
 * (enabled only). Admin writes invalidate this key too.
 */
export const ENABLED_OAUTH_APPS_KEY = ["oauth-apps", "enabled"] as const

export function useEnabledOauthApps({ enabled = true } = {}) {
  return useQuery({
    queryKey: ENABLED_OAUTH_APPS_KEY,
    queryFn: () => OauthAppsService.listEnabledOauthApps(),
    enabled,
  })
}
