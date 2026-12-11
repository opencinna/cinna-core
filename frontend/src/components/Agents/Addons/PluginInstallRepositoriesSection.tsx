import type { LLMPluginMarketplacePluginPublic } from "@/client"
import { RepositoryNeedRow } from "@/components/Catalog/RepositoryNeedRow"
import { ListRowGroup } from "@/components/Common/ListRow"
import { Label } from "@/components/ui/label"
import { installRepositorySummary } from "@/utils/pluginNeeds"

/**
 * The repositories a marketplace plugin works with, in step 2 of Add addon.
 * The caption sits above the rows because it applies to each one; when it
 * says that installing lets the agent use them, the install request does too,
 * so the dialog that sends the request decides it.
 */
export function PluginInstallRepositoriesSection({
  plugin,
  caption,
}: {
  plugin: LLMPluginMarketplacePluginPublic | null | undefined
  caption: string | null
}) {
  const repositories = plugin?.components?.repositories ?? []
  if (repositories.length === 0) return null

  return (
    <div className="space-y-1.5">
      <Label>Repositories</Label>
      {caption && <p className="text-xs text-muted-foreground">{caption}</p>}
      <ListRowGroup>
        {repositories.map((need) => (
          <RepositoryNeedRow
            key={need.role}
            need={need}
            wrapMeta={!!need.url}
            summary={installRepositorySummary(need)}
          />
        ))}
      </ListRowGroup>
    </div>
  )
}
