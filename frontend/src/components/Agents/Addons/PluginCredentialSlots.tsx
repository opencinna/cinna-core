import { useQuery } from "@tanstack/react-query"

import type {
  LLMPluginMarketplacePluginPublic,
  SkillCredentialProvisionPublic,
} from "@/client"
import { LlmPluginsService } from "@/client"
import { CredentialPreviewBlock } from "@/components/Catalog/CredentialPreviewBlock"
import { SkillCredentialSlotRow } from "@/components/Catalog/SkillCredentialSlotRow"
import { SkillProvisionRow } from "@/components/Catalog/SkillInstallCredentialsSection"
import { CREDENTIALS_READY } from "@/utils/pluginNeeds"
import {
  PROVIDED_BY_COPY,
  type SlotPhase,
  slotOutcomeCopy,
  slotProvidedBy,
} from "@/utils/skillCredentials"

/** The meta-line form of "no OAuth app on this server serves this slot". */
export const NO_OAUTH_APP_SHORT = "No OAuth app on this server"

/** The dot label for the same state: who can fix it, and where. */
export function noOAuthAppSentence(slot: string): string {
  return `No OAuth application on this Cinna server serves ${slot}. Ask an admin.`
}

/** The plugin install preview's cache key. */
export function pluginInstallPreviewKey(agentId: string, pluginId: string) {
  return ["llm-plugins-install-preview", agentId, pluginId] as const
}

/**
 * How many distinct slots a marketplace entry declares, from its stored
 * components (`(type, slot)` dedupe, as the server merges them). `null` when
 * the entry carries no components, so the count is unknown.
 */
function declaredSlotCount(
  plugin: LLMPluginMarketplacePluginPublic | undefined,
): number | null {
  const credentials = plugin?.components?.credentials
  if (!credentials) return null
  return new Set(credentials.map((slot) => `${slot.type}:${slot.slot}`)).size
}

interface PluginProvisionRowProps {
  item: SkillCredentialProvisionPublic
  phase: SlotPhase
}

/**
 * One slot of a marketplace plugin install, before it or after it. The
 * catalog row, plus the one state only a plugin slot has: an `oauth2_app`
 * slot that still needs the user and that no OAuth application on this
 * server serves. That is an admin's fix, so the row says so — advisory, the
 * install still goes ahead.
 */
export function PluginProvisionRow({ item, phase }: PluginProvisionRowProps) {
  const noApp =
    item.type === "oauth2_app" &&
    !item.oauth_app &&
    slotOutcomeCopy(item).needsSetup
  if (!noApp) return <SkillProvisionRow item={item} phase={phase} />
  return (
    <SkillCredentialSlotRow
      slot={item.slot}
      type={item.type}
      description={item.description}
      status={{ tone: "warning", label: noOAuthAppSentence(item.slot) }}
      summary={NO_OAUTH_APP_SHORT}
      facts={[PROVIDED_BY_COPY[slotProvidedBy(item.provided_by)].sentence]}
    />
  )
}

interface PluginInstallCredentialsSectionProps {
  agentId: string
  /** The marketplace entry being installed. */
  plugin: LLMPluginMarketplacePluginPublic | undefined
  pluginId: string
}

/**
 * "If I add this marketplace plugin to this agent, which credentials will it
 * use or ask for?" — S9, step 2 of Add addon. The plugin twin of
 * `SkillInstallCredentialsSection`: its own query, the same block.
 */
export function PluginInstallCredentialsSection({
  agentId,
  plugin,
  pluginId,
}: PluginInstallCredentialsSectionProps) {
  const preview = useQuery({
    queryKey: pluginInstallPreviewKey(agentId, pluginId),
    queryFn: () =>
      LlmPluginsService.previewAgentPluginInstall({ agentId, pluginId }),
    enabled: !!agentId,
  })

  if (!agentId) return null

  return (
    <CredentialPreviewBlock
      items={preview.data ? (preview.data.credentials ?? []) : undefined}
      isError={preview.isError}
      error={preview.error}
      onRetry={() => preview.refetch()}
      expectedCount={declaredSlotCount(plugin)}
      readySummary={
        plugin?.components?.repositories?.length ? CREDENTIALS_READY : undefined
      }
      renderRow={(item) => (
        <PluginProvisionRow
          key={`${item.type}:${item.slot}`}
          item={item}
          phase="preview"
        />
      )}
    />
  )
}
