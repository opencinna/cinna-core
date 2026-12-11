import type { GitHubInstallationPublic } from "@/client"
import { ListRow } from "@/components/Common/ListRow"
import { Button } from "@/components/ui/button"

/** One GitHub account or organization that gave Cinna's app access. */
export function GitHubInstallationRow({
  installation,
  onManage,
}: {
  installation: GitHubInstallationPublic
  /** The user is leaving for GitHub to change this access. */
  onManage: () => void
}) {
  return (
    <ListRow
      title={installation.owner}
      meta={
        installation.repository_selection === "all"
          ? "All repositories"
          : "Selected repositories"
      }
    >
      <Button variant="link" size="sm" className="px-0" asChild>
        <a
          href={installation.manage_url}
          target="_blank"
          rel="noopener noreferrer"
          aria-label={`Manage repository access of ${installation.owner}`}
          onClick={onManage}
        >
          Manage
        </a>
      </Button>
    </ListRow>
  )
}
