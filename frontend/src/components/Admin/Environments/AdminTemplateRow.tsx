import type { AdminTemplateInfoPublic } from "@/client"
import { ListRow, RowInfo, type RowStatus } from "@/components/Common/ListRow"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"

function templateStatus(template: AdminTemplateInfoPublic): RowStatus {
  const outdated = template.outdated_envs ?? 0
  if (outdated > 0) return { tone: "warning", label: `${outdated} outdated` }
  if (template.total_envs > 0) return { tone: "on", label: "All current" }
  return { tone: "off", label: "No environments" }
}

function plural(count: number, noun: string): string {
  return `${count} ${noun}${count === 1 ? "" : "s"}`
}

interface AdminTemplateRowProps {
  template: AdminTemplateInfoPublic
  /** Narrows the table to this template's outdated environments. */
  onShowOutdated: (envName: string) => void
}

/**
 * One environment template: what its Dockerfile pins and how far the fleet's
 * move to it has got. Shared by the Templates card and its Sheet.
 *
 * The engine pins sit in `RowInfo`, not on the meta line: they are the same
 * across templates, so they do not tell two rows apart.
 */
export function AdminTemplateRow({
  template,
  onShowOutdated,
}: AdminTemplateRowProps) {
  const outdated = template.outdated_envs ?? 0
  const imageVersion = template.image_version || null
  const opencode = template.opencode_version || null
  const claudeCode = template.claude_code_version || null
  const sdk = template.claude_agent_sdk_version || null

  const meta = [
    plural(template.total_envs, "environment"),
    outdated > 0 && `${outdated} outdated`,
  ]
    .filter(Boolean)
    .join(" · ")

  return (
    <ListRow
      status={templateStatus(template)}
      title={<span className="font-mono">{template.env_name}</span>}
      badges={
        imageVersion && (
          <Badge variant="outline" className="h-5">
            {imageVersion}
          </Badge>
        )
      }
      meta={meta}
      flags={
        <RowInfo
          facts={[
            opencode && `OpenCode ${opencode}`,
            claudeCode && `Claude Code ${claudeCode}`,
            sdk && `Agent SDK ${sdk}`,
          ]}
        />
      }
    >
      {outdated > 0 && (
        <Button
          variant="ghost"
          size="sm"
          className="h-7 text-xs"
          onClick={() => onShowOutdated(template.env_name)}
        >
          Show outdated
        </Button>
      )}
    </ListRow>
  )
}
