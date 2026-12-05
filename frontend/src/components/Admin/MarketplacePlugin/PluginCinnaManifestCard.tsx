import { KeyRound } from "lucide-react"
import { useState } from "react"

import type { LLMPluginMarketplacePluginPublic } from "@/client"
import { PreviewList } from "@/components/Common/PreviewList"
import { Alert, AlertDescription } from "@/components/ui/alert"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { mergeCredentialSlots } from "@/utils/pluginCredentials"
import { PluginCinnaManifestSlotRow } from "./PluginCinnaManifestSlotRow"
import { PluginCinnaManifestSlotsSheet } from "./PluginCinnaManifestSlotsSheet"

/**
 * "Is this plugin wired before users add it?" (S4): the manifest's warnings
 * and every merged credential slot, each `oauth2_app` slot with the app it
 * resolves to on this server. Absent when the plugin has no Cinna manifest,
 * no declared slot and no warning. Read-only.
 */
export function PluginCinnaManifestCard({
  plugin,
}: {
  plugin: LLMPluginMarketplacePluginPublic
}) {
  const [showAll, setShowAll] = useState(false)
  const components = plugin.components
  const slots = mergeCredentialSlots(components?.credentials)
  const warnings = components?.warnings ?? []

  if (
    !components ||
    (!components.has_cinna_manifest &&
      slots.length === 0 &&
      warnings.length === 0)
  ) {
    return null
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex min-w-0 items-center gap-2">
          <KeyRound className="h-5 w-5" />
          Cinna manifest
        </CardTitle>
        <CardDescription>
          Credentials users connect when they add this plugin.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {warnings.length > 0 && (
          <Alert>
            <AlertDescription>
              <ul className="space-y-1">
                {warnings.map((warning, index) => (
                  // Keyed by position: two warnings may share a code and message; the list is rebuilt whole.
                  <li key={index} className="break-words">
                    {warning.message}
                  </li>
                ))}
              </ul>
            </AlertDescription>
          </Alert>
        )}
        <PreviewList
          items={slots}
          getKey={(item) => `${item.type}:${item.slot}`}
          renderItem={(item) => <PluginCinnaManifestSlotRow item={item} />}
          errorFallback="Couldn't read the plugin's credentials"
          empty={
            <p className="text-sm text-muted-foreground">
              The manifest declares no credentials.
            </p>
          }
          onShowAll={() => setShowAll(true)}
        />
      </CardContent>
      <PluginCinnaManifestSlotsSheet
        slots={slots}
        pluginName={plugin.name}
        open={showAll}
        onOpenChange={setShowAll}
      />
    </Card>
  )
}
