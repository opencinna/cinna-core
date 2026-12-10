import type { PluginRepositoryNeed } from "@/client"
import { ListRow, RowInfo } from "@/components/Common/ListRow"
import {
  chosenRepositoryLabel,
  repositoryAccessLabel,
  shortUrl,
} from "@/utils/pluginNeeds"

/**
 * One repository a plugin works with, read-only: the same row on the admin's
 * Cinna manifest card and in the Add addon dialog.
 *
 * Access comes first on the meta line, so a long URL truncates instead of it.
 */
export function RepositoryNeedRow({ need }: { need: PluginRepositoryNeed }) {
  return (
    <ListRow
      title={<span className="font-mono">{need.role}</span>}
      meta={
        <>
          {repositoryAccessLabel(need.access)} ·{" "}
          {need.url ? (
            // Underlined on focus too: the truncating meta line clips a ring.
            <a
              href={need.url}
              target="_blank"
              rel="noopener noreferrer"
              className="hover:underline focus-visible:underline"
            >
              {shortUrl(need.url)}
            </a>
          ) : (
            chosenRepositoryLabel(need.owner)
          )}
        </>
      }
      // Omitted when empty: `ListRow` draws the flags cluster whenever set.
      flags={
        need.description ? <RowInfo facts={[need.description]} /> : undefined
      }
    />
  )
}
