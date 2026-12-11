import type { ReactNode } from "react"

import type { PluginNeedsMcpServer } from "@/client"
import { ListRow, RowInfo, type RowStatus } from "@/components/Common/ListRow"

/**
 * One MCP server an installed plugin works with: the same row in an addon's
 * detail dialog and in the chat's Finish setup.
 */
export function McpNeedRow({
  need,
  status,
  summary,
  action,
  wrapMeta,
}: {
  need: PluginNeedsMcpServer
  status: RowStatus
  summary?: ReactNode
  /** At most one control. */
  action?: ReactNode
  /** The user must read the whole summary before they act on it. */
  wrapMeta?: boolean
}) {
  return (
    <ListRow
      status={status}
      wrapMeta={wrapMeta}
      title={need.server}
      meta={summary}
      flags={
        need.description ? <RowInfo facts={[need.description]} /> : undefined
      }
    >
      {action}
    </ListRow>
  )
}
