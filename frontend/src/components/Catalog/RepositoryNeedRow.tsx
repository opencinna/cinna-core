import type { ReactNode } from "react"

import type { PluginRepositoryNeed } from "@/client"
import { ListRow, RowInfo, type RowStatus } from "@/components/Common/ListRow"
import {
  chosenRepositoryLabel,
  repositoryAccessLabel,
  shortUrl,
} from "@/utils/pluginNeeds"

interface RepositoryNeedRowProps {
  need: PluginRepositoryNeed
  /** How an installed plugin stands with it. */
  status?: RowStatus
  /** Replaces the meta line. */
  summary?: string
  /** The row's `RowInfo`; its description when left out. */
  facts?: Array<string | null>
  /** At most one inline control. */
  action?: ReactNode
  /** The URL is what is being agreed to: let it wrap rather than truncate. */
  wrapMeta?: boolean
}

/**
 * One repository a plugin works with: the same row on the admin's Cinna
 * manifest card, in the Add addon dialog, on the Addons tab and in the chat.
 *
 * Access comes first on the meta line, so a long URL truncates instead of it.
 */
export function RepositoryNeedRow({
  need,
  status,
  summary,
  facts,
  action,
  wrapMeta,
}: RepositoryNeedRowProps) {
  // Omitted when empty: `ListRow` draws the flags cluster whenever set.
  const info = (facts ?? [need.description]).filter(Boolean)

  return (
    <ListRow
      status={status}
      wrapMeta={wrapMeta}
      title={<span className="font-mono">{need.role}</span>}
      meta={
        summary ?? (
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
        )
      }
      flags={info.length > 0 ? <RowInfo facts={info} /> : undefined}
    >
      {action}
    </ListRow>
  )
}
