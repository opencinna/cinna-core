import type { PluginMcpNeed } from "@/client"
import { ListRow, RowInfo } from "@/components/Common/ListRow"
import { Badge } from "@/components/ui/badge"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { mcpAuthLabel, mcpTransportLabel } from "@/utils/marketplace"
import { shortUrl } from "@/utils/pluginNeeds"

/** One MCP server a plugin needs, read-only. */
export function PluginCinnaManifestMcpRow({ need }: { need: PluginMcpNeed }) {
  const remote = need.transport === "http" || need.transport === "sse"
  // `none` means the plugin's files name no sign-in, not that there is none,
  // so it never reaches `mcpAuthLabel` ("no auth").
  const auth = need.auth === "none" ? null : mcpAuthLabel(need.auth)

  const facts = [
    need.description,
    remote && need.auth === "none" && "The plugin doesn't say how to sign in",
    remote &&
      !need.url &&
      "Its address isn't shown because it isn't a plain https address",
  ].filter(Boolean) as string[]

  return (
    <ListRow
      title={need.server}
      badges={
        <Badge variant="outline" className="h-5 shrink-0">
          {mcpTransportLabel(need.transport)}
        </Badge>
      }
      // Auth first, so a long URL truncates instead of it.
      meta={
        auth || need.url ? (
          <>
            {auth}
            {auth && need.url && " · "}
            {need.url && (
              // Plain text, not a link: an MCP endpoint isn't a page.
              <Tooltip>
                <TooltipTrigger asChild>
                  <span>{shortUrl(need.url)}</span>
                </TooltipTrigger>
                <TooltipContent
                  side="top"
                  className="max-w-xs break-all text-xs"
                >
                  {need.url}
                </TooltipContent>
              </Tooltip>
            )}
          </>
        ) : undefined
      }
      flags={facts.length > 0 ? <RowInfo facts={facts} /> : undefined}
    />
  )
}
