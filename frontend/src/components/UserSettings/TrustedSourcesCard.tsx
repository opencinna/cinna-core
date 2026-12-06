import { useQuery } from "@tanstack/react-query"
import { PackageCheck } from "lucide-react"
import { useState } from "react"

import { CapabilitiesService } from "@/client"
import { PREVIEW_COUNT, PreviewList } from "@/components/Common/PreviewList"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { TRUSTED_SOURCES_QUERY_KEY } from "@/utils/capabilities"
import { AllTrustedSourcesSheet } from "./AllTrustedSourcesSheet"
import { TrustedSourceRow } from "./TrustedSourceRow"

/**
 * S4 — Auto-install sources, Settings › Security: the sources whose addons
 * this user's agents install without asking, each a standing grant like a
 * connected app, and the same one-click way to cut it off. Rows are created
 * only from a chat proposal's "Always install from…", so there is no header
 * button. The server sends them newest first.
 */
export function TrustedSourcesCard() {
  const [sheetOpen, setSheetOpen] = useState(false)
  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: TRUSTED_SOURCES_QUERY_KEY,
    queryFn: () =>
      CapabilitiesService.listTrustedSources({ includeLocalAgents: true }),
  })
  const rows = data?.data ?? []
  const policyOff =
    !!data && (data.policy.agent_proposals || "auto_allowed") !== "auto_allowed"

  // Turned off on this server and nothing saved: nothing to show or revoke.
  if (policyOff && rows.length === 0) return null

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex min-w-0 items-center gap-2">
          <PackageCheck className="h-5 w-5 shrink-0" />
          Auto-install sources
        </CardTitle>
        <CardDescription>
          Sources whose addons your agents install without asking.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-2">
        <PreviewList
          items={rows}
          previewCount={PREVIEW_COUNT}
          getKey={(row) => row.id}
          renderItem={(row) => <TrustedSourceRow row={row} />}
          isLoading={isLoading}
          isError={isError}
          error={error}
          onRetry={() => refetch()}
          errorFallback="Couldn't load auto-install sources"
          empty={
            <p className="text-sm text-muted-foreground">
              Sources you mark “Always install from…” on an agent's proposal
              appear here; until then nothing installs without your click.
            </p>
          }
          onShowAll={() => setSheetOpen(true)}
        />
        {policyOff && (
          <p className="text-xs text-muted-foreground">
            Auto-install is turned off on this server, so these sources are not
            used now.
          </p>
        )}
      </CardContent>
      <AllTrustedSourcesSheet
        rows={rows}
        open={sheetOpen}
        onOpenChange={setSheetOpen}
      />
    </Card>
  )
}
