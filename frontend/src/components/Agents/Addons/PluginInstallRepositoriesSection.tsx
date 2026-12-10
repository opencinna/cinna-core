import type { LLMPluginMarketplacePluginPublic } from "@/client"
import { RepositoryNeedRow } from "@/components/Catalog/RepositoryNeedRow"
import { ListRowGroup } from "@/components/Common/ListRow"
import { Label } from "@/components/ui/label"
import { WORKS_IN_DESKTOP_FOR_NOW } from "@/utils/pluginNeeds"

/**
 * The repositories a marketplace plugin works with, in step 2 of Add addon.
 * Information only: it never blocks the install and adds nothing to the
 * request. The caption sits above the rows because it applies to each one.
 */
export function PluginInstallRepositoriesSection({
  plugin,
}: {
  plugin: LLMPluginMarketplacePluginPublic | null | undefined
}) {
  const repositories = plugin?.components?.repositories ?? []
  if (repositories.length === 0) return null

  return (
    <div className="space-y-1.5">
      <Label>Repositories</Label>
      <p className="text-xs text-muted-foreground">
        {WORKS_IN_DESKTOP_FOR_NOW}
      </p>
      <ListRowGroup>
        {repositories.map((need) => (
          <RepositoryNeedRow key={need.role} need={need} />
        ))}
      </ListRowGroup>
    </div>
  )
}
