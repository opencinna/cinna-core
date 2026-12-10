import type { ReactNode } from "react"

import type { SkillCredentialProvisionPublic } from "@/client"
import { ListRowGroup } from "@/components/Common/ListRow"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import { Label } from "@/components/ui/label"
import { Skeleton } from "@/components/ui/skeleton"
import {
  countSlotsNeedingSetup,
  slotOutcomeSummary,
} from "@/utils/skillCredentials"

interface CredentialPreviewBlockProps {
  /** The preview's items; `undefined` while nothing has loaded. */
  items: SkillCredentialProvisionPublic[] | undefined
  isError: boolean
  error: unknown
  onRetry: () => void
  /**
   * How many slots the thing being installed declares, when the host already
   * knows: it sizes the skeleton, and `0` keeps a failed or loading preview
   * of something that needs nothing off screen. `null` when unknown.
   */
  expectedCount: number | null
  /**
   * Replaces the summary line when no slot needs setup, for a host where
   * "Ready to use on this agent." would claim more than the credentials.
   */
  readySummary?: string
  /** One row per item. */
  renderRow: (item: SkillCredentialProvisionPublic) => ReactNode
}

/**
 * The "Credentials" block of an install form: which credentials this install
 * would use or ask for on the chosen agent, as rows, with the one summary
 * line under them.
 *
 * Presentational only. The catalog skill (`SkillInstallCredentialsSection`)
 * and the marketplace plugin (`PluginInstallCredentialsSection`) each own
 * their query and place this block, so the two install kinds read the same
 * (§2 "The same entity, before and after").
 *
 * Advisory: it never blocks the host's submit.
 */
export function CredentialPreviewBlock({
  items,
  isError,
  error,
  onRetry,
  expectedCount,
  readySummary,
  renderRow,
}: CredentialPreviewBlockProps) {
  let body: ReactNode
  if (items) {
    if (items.length === 0) return null
    const ready = countSlotsNeedingSetup(items) === 0
    body = (
      <>
        <ListRowGroup>{items.map(renderRow)}</ListRowGroup>
        <p className="text-xs text-muted-foreground">
          {(ready && readySummary) || slotOutcomeSummary(items, "preview")}
        </p>
      </>
    )
  } else if (isError) {
    // Something known to need nothing has nothing to warn about.
    if (expectedCount === 0) return null
    body = (
      <QueryErrorAlert
        error={error}
        fallback="Couldn't check this agent's credentials"
        onRetry={onRetry}
        compact
      />
    )
  } else {
    if (!expectedCount) return null
    body = Array.from({ length: expectedCount }, (_, index) => (
      <Skeleton key={index} className="h-[44px] w-full" />
    ))
  }

  return (
    <div className="space-y-1.5">
      <Label>Credentials</Label>
      {body}
    </div>
  )
}
