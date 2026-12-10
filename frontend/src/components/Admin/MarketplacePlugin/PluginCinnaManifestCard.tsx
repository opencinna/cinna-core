import { ListChecks } from "lucide-react"
import { Fragment, type ReactNode, useState } from "react"

import type { LLMPluginMarketplacePluginPublic } from "@/client"
import { RepositoryNeedRow } from "@/components/Catalog/RepositoryNeedRow"
import { PreviewList } from "@/components/Common/PreviewList"
import { Alert, AlertDescription } from "@/components/ui/alert"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Separator } from "@/components/ui/separator"
import { mergeCredentialSlots } from "@/utils/pluginCredentials"
import { PluginCinnaManifestMcpRow } from "./PluginCinnaManifestMcpRow"
import { PluginCinnaManifestNeedsSheet } from "./PluginCinnaManifestNeedsSheet"
import { PluginCinnaManifestSlotRow } from "./PluginCinnaManifestSlotRow"

interface NeedsSectionProps<T> {
  title: string
  /** The "Show all" sheet's description. */
  description: string
  items: T[]
  getKey: (item: T) => string
  renderItem: (item: T) => ReactNode
}

/** One kind of need: its first rows, and a Sheet with all of them. */
function NeedsSection<T>({
  title,
  description,
  items,
  getKey,
  renderItem,
}: NeedsSectionProps<T>) {
  const [showAll, setShowAll] = useState(false)
  return (
    <section className="space-y-2">
      <h3 className="text-sm font-medium">
        {title} · {items.length}
      </h3>
      {/* The data arrives with the page and the card skips an empty kind, so
          neither the error nor the empty branch can show here. */}
      <PreviewList
        items={items}
        getKey={getKey}
        renderItem={renderItem}
        errorFallback="Couldn't read the plugin's needs"
        empty={null}
        onShowAll={() => setShowAll(true)}
      />
      <PluginCinnaManifestNeedsSheet
        title={title}
        description={description}
        open={showAll}
        onOpenChange={setShowAll}
      >
        {items.map((item) => (
          <Fragment key={getKey(item)}>{renderItem(item)}</Fragment>
        ))}
      </PluginCinnaManifestNeedsSheet>
    </section>
  )
}

/**
 * "What does this plugin need before users add it?" (S4): the manifest's
 * warnings, then the credentials, repositories and MCP servers it declares,
 * one section per kind that has any. Absent when the plugin has no Cinna
 * manifest, no need of any kind and no warning. Read-only.
 */
export function PluginCinnaManifestCard({
  plugin,
}: {
  plugin: LLMPluginMarketplacePluginPublic
}) {
  const components = plugin.components
  if (!components) return null

  const slots = mergeCredentialSlots(components.credentials)
  const repositories = components.repositories ?? []
  const mcp = components.mcp ?? []
  const warnings = components.warnings ?? []

  const sections: { key: string; body: ReactNode }[] = []
  if (slots.length > 0) {
    sections.push({
      key: "credentials",
      body: (
        <NeedsSection
          title="Credentials"
          description={`Credentials users connect when they add ${plugin.name}.`}
          items={slots}
          getKey={(item) => `${item.type}:${item.slot}`}
          renderItem={(item) => <PluginCinnaManifestSlotRow item={item} />}
        />
      ),
    })
  }
  if (repositories.length > 0) {
    sections.push({
      key: "repositories",
      body: (
        <NeedsSection
          title="Repositories"
          description={`Repositories ${plugin.name} works with.`}
          items={repositories}
          getKey={(need) => need.role}
          renderItem={(need) => <RepositoryNeedRow need={need} />}
        />
      ),
    })
  }
  if (mcp.length > 0) {
    sections.push({
      key: "mcp",
      body: (
        <NeedsSection
          title="MCP servers"
          description={`MCP servers ${plugin.name} needs.`}
          items={mcp}
          getKey={(need) => need.server}
          renderItem={(need) => <PluginCinnaManifestMcpRow need={need} />}
        />
      ),
    })
  }

  const nothingToList = sections.length === 0 && warnings.length === 0
  if (nothingToList && !components.has_cinna_manifest) return null

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex min-w-0 items-center gap-2">
          <ListChecks className="h-5 w-5" />
          Cinna manifest
        </CardTitle>
        <CardDescription>
          What this plugin needs: credentials, repositories and MCP servers.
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
        {sections.map((section, index) => (
          <Fragment key={section.key}>
            {index > 0 && <Separator />}
            {section.body}
          </Fragment>
        ))}
        {nothingToList && (
          <p className="text-sm text-muted-foreground">
            No credentials, repositories or MCP servers were declared at the
            last sync.
          </p>
        )}
      </CardContent>
    </Card>
  )
}
