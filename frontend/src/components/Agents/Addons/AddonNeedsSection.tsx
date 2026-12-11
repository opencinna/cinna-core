import { RepositoryNeedRow } from "@/components/Catalog/RepositoryNeedRow"
import { ListRowGroup } from "@/components/Common/ListRow"
import { Button } from "@/components/ui/button"
import { Label } from "@/components/ui/label"
import { type AddonNeeds, repositoryRowCopy } from "@/utils/pluginNeeds"

/**
 * What an installed plugin needs, read-only, in its detail dialog. Everything
 * to do about it is in the Finish setup dialog the link leads to.
 */
export function AddonNeedsSection({
  needs,
  onSetUp,
}: {
  needs: AddonNeeds
  onSetUp: () => void
}) {
  const repositories = needs.plugin.repositories ?? []
  if (repositories.length === 0 && !needs.isOwner) return null

  return (
    <div className="space-y-1.5">
      {repositories.length > 0 && (
        <div className="space-y-1.5">
          <Label>Repositories</Label>
          <ListRowGroup>
            {repositories.map((need) => (
              <RepositoryNeedRow
                key={need.role}
                need={need}
                {...repositoryRowCopy(need, needs.isOwner)}
              />
            ))}
          </ListRowGroup>
        </div>
      )}
      {needs.isOwner && (
        <Button
          type="button"
          variant="link"
          className="h-auto px-0"
          onClick={onSetUp}
        >
          Set up
        </Button>
      )}
    </div>
  )
}
