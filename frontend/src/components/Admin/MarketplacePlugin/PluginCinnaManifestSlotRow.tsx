import { useQuery } from "@tanstack/react-query"

import { OauthAppsService } from "@/client"
import { SkillCredentialSlotRow } from "@/components/Catalog/SkillCredentialSlotRow"
import type { RowStatus } from "@/components/Common/ListRow"
import {
  credentialSourceFact,
  type MergedCredentialSlot,
} from "@/utils/pluginCredentials"

/** Shared with `invalidateOauthApps`, so an app write re-asks every row. */
export const OAUTH_APP_MATCH_KEY = "oauth-app-match"

/**
 * Which OAuth app on this server an `oauth2_app` slot resolves to. The server
 * owns the match rule (`GET /oauth-apps/match`, longest prefix first), so the
 * first app it answers with is the one an install would pick.
 */
function useMatchedOauthApp(slot: string, enabled: boolean) {
  return useQuery({
    queryKey: [OAUTH_APP_MATCH_KEY, slot],
    queryFn: () => OauthAppsService.matchOauthApps({ serviceUri: slot }),
    enabled,
    select: (result) => result.data[0] ?? null,
  })
}

/**
 * One merged slot of a plugin, read-only (S4): the shared credential slot row
 * with, for an `oauth2_app` slot, the app it resolves to on this server.
 */
export function PluginCinnaManifestSlotRow({
  item,
}: {
  item: MergedCredentialSlot
}) {
  const isOauthApp = item.type === "oauth2_app"
  const match = useMatchedOauthApp(item.slot, isOauthApp)

  let status: RowStatus | undefined
  let summary = "Each user connects their own"
  if (isOauthApp) {
    if (match.isError) {
      status = { tone: "warning", label: "Couldn't check OAuth apps" }
      summary = "Couldn't check OAuth apps"
    } else if (match.isPending) {
      summary = "Checking OAuth apps…"
    } else if (match.data) {
      status = { tone: "on", label: `Uses ${match.data.name}` }
      summary = `Uses ${match.data.name}`
    } else {
      status = {
        tone: "warning",
        label: `No OAuth app on this server matches ${item.slot}`,
      }
      summary = "No OAuth app on this server"
    }
  }

  return (
    <SkillCredentialSlotRow
      slot={item.slot}
      type={item.type}
      description={item.description}
      status={status}
      summary={summary}
      facts={item.sources.map(credentialSourceFact)}
    />
  )
}
