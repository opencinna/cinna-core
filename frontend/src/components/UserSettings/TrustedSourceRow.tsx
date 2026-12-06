import { useMutation, useQueryClient } from "@tanstack/react-query"
import { PackageCheck, ShieldOff } from "lucide-react"

import { CapabilitiesService, type CapabilitySourceTrustPublic } from "@/client"
import { PendingSlot } from "@/components/Catalog/PendingSlot"
import { ListRow, RowInfo } from "@/components/Common/ListRow"
import { formatRelativeTimestamp } from "@/components/Common/RelativeTime"
import { Button } from "@/components/ui/button"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import useCustomToast from "@/hooks/useCustomToast"
import { getErrorMessage } from "@/utils"
import { TRUSTED_SOURCES_QUERY_KEY } from "@/utils/capabilities"

/** The fact that tells two rows for one source apart. */
export function trustScopeLabel(row: CapabilitySourceTrustPublic): string {
  return row.scope === "user"
    ? "All my agents"
    : `${row.agent_name || "One agent"} only`
}

/**
 * One auto-install source, as a P3 row shared by the card and its Sheet.
 * Revoking is reversible (the next proposal offers the trust again) and
 * breaks nothing, so it is one click with no confirm.
 */
export function TrustedSourceRow({
  row,
}: {
  row: CapabilitySourceTrustPublic
}) {
  const queryClient = useQueryClient()
  const { showSuccessToast, showErrorToast } = useCustomToast()
  const scope = trustScopeLabel(row)
  const added = formatRelativeTimestamp(row.created_at)

  const revoke = useMutation({
    mutationFn: () =>
      CapabilitiesService.deleteTrustedSource({ trustId: row.id }),
    onSuccess: () =>
      showSuccessToast(`${row.source_name} no longer installs without asking`),
    onError: (error) =>
      showErrorToast(getErrorMessage(error, "Couldn't stop auto-installing")),
    // A row already gone 404s; the refetch is what clears it.
    onSettled: () =>
      queryClient.invalidateQueries({ queryKey: TRUSTED_SOURCES_QUERY_KEY }),
  })

  return (
    <ListRow
      icon={
        <span className="flex h-6 w-6 items-center justify-center rounded-md bg-muted">
          <PackageCheck className="h-3.5 w-3.5 text-muted-foreground" />
        </span>
      }
      title={row.source_name}
      meta={scope}
      flags={<RowInfo facts={[added && `Added ${added}`]} />}
    >
      {revoke.isPending ? (
        <PendingSlot label="Revoking…" />
      ) : (
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              variant="ghost"
              size="icon"
              className="h-7 w-7 text-muted-foreground opacity-0 transition-opacity hover:text-destructive focus-visible:opacity-100 group-hover:opacity-100"
              aria-label={`Stop auto-installing from ${row.source_name} (${scope})`}
              onClick={() => revoke.mutate()}
            >
              <ShieldOff className="h-3.5 w-3.5" />
            </Button>
          </TooltipTrigger>
          <TooltipContent side="top" className="text-xs">
            Stop auto-installing
          </TooltipContent>
        </Tooltip>
      )}
    </ListRow>
  )
}
