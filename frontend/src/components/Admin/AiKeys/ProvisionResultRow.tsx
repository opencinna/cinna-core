import { useMutation, useQueryClient } from "@tanstack/react-query"
import { Loader2, RefreshCw } from "lucide-react"

import {
  type AdminAIKeyRow,
  AdminAiKeysService,
  type MembershipProvisioningStatus,
} from "@/client"
import type { ApiError } from "@/client/core/ApiError"
import { ListRow, type RowStatus } from "@/components/Common/ListRow"
import { Button } from "@/components/ui/button"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import useCustomToast from "@/hooks/useCustomToast"
import { handleError } from "@/utils"
import {
  describeProvisionError,
  membershipStatusMeta,
} from "@/utils/keyProvisioning"
import {
  AI_PROVIDERS_QUERY_KEY,
  MANAGED_CREDENTIALS_QUERY_PREFIX,
} from "../LlmProviders/providerTypes"
import { AccessBadge } from "./AccessBadge"
import { AI_KEYS_QUERY_PREFIX } from "./aiKeys"

/**
 * One person's line in the grant's result, as the dialog knows it.
 *
 * - `added` — a new member; `status` follows the keys list while it moves.
 * - `already` — was a member before; left untouched by the grant.
 * - `skipped` — the server did not add them, with its reason code.
 */
export type ProvisionOutcome =
  | {
      kind: "added" | "already"
      membershipId: string
      status: MembershipProvisioningStatus
      error: string | null
      access: AdminAIKeyRow["access"]
    }
  | { kind: "skipped"; reason: string }

const SKIP_REASON_COPY: Record<string, string> = {
  user_not_found: "account not found",
  user_inactive: "account is not active",
  provision_failed: "the key could not be set up",
}

/** Whether this outcome is still moving (no health to show yet). */
export function outcomeInFlight(outcome: ProvisionOutcome): boolean {
  return (
    outcome.kind === "added" && membershipStatusMeta(outcome.status).inFlight
  )
}

/** Ready = holds a key or a copy, whether added now or already a member. */
export function outcomeReady(outcome: ProvisionOutcome): boolean {
  if (outcome.kind === "skipped") return false
  return outcome.status === "provisioned" || outcome.status === "not_applicable"
}

function describe(outcome: ProvisionOutcome): string {
  if (outcome.kind === "skipped") {
    const reason = SKIP_REASON_COPY[outcome.reason] || outcome.reason
    return reason ? `Not added · ${reason}` : "Not added"
  }
  if (outcome.kind === "already" && outcome.status !== "failed") {
    return "Already had a key"
  }
  if (outcome.status === "not_applicable") return "Copy given"
  if (outcome.status === "failed") {
    return `Key failed · ${describeProvisionError(outcome.error)}`
  }
  const label = membershipStatusMeta(outcome.status).adminLabel
  // A queued row (`pending`) is in back-off after a failed attempt and says
  // why. A `minting` row is a live attempt: after Retry it still carries the
  // previous attempt's `last_error`, which would misread as its own.
  return outcome.status === "pending" && outcome.error
    ? `${label} · ${describeProvisionError(outcome.error)}`
    : label
}

function statusFor(outcome: ProvisionOutcome): RowStatus | undefined {
  if (outcome.kind === "skipped") return { tone: "error", label: "Not added" }
  const status = outcome.status
  if (status === "failed") return { tone: "error", label: "Key failed" }
  // In flight: no health yet, so no dot.
  if (membershipStatusMeta(status).inFlight) return undefined
  // The dot follows the live status for both kinds: an existing member can be
  // failed or suspended, and an added one can settle suspended.
  if (status === "provisioned" || status === "not_applicable") {
    return { tone: "on", label: "Has a key" }
  }
  return { tone: "off", label: membershipStatusMeta(status).adminLabel }
}

function PendingSlot({ label }: { label: string }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span className="flex h-7 w-7 items-center justify-center">
          <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" />
          <span className="sr-only">{label}</span>
        </span>
      </TooltipTrigger>
      <TooltipContent side="top" className="text-xs">
        {label}
      </TooltipContent>
    </Tooltip>
  )
}

interface ProvisionResultRowProps {
  label: string
  outcome: ProvisionOutcome
}

/**
 * A plain P3 row with no `⋯`: the person, where their key stands, the access
 * badge once the key has one, and the one recovery verb (Retry) on a failure.
 */
export function ProvisionResultRow({
  label,
  outcome,
}: ProvisionResultRowProps) {
  const queryClient = useQueryClient()
  const { showSuccessToast, showErrorToast } = useCustomToast()

  const retryMutation = useMutation({
    mutationFn: (membershipId: string) =>
      AdminAiKeysService.retryAiKey({ membershipId }),
    onSuccess: () => showSuccessToast("Key creation started."),
    onError: (error: ApiError) => handleError.call(showErrorToast, error),
    // Returned, so the mutation stays pending until the row has refetched
    // into its new status — otherwise Retry flashes back for a moment.
    onSettled: () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: AI_KEYS_QUERY_PREFIX }),
        queryClient.invalidateQueries({ queryKey: AI_PROVIDERS_QUERY_KEY }),
        queryClient.invalidateQueries({
          queryKey: MANAGED_CREDENTIALS_QUERY_PREFIX,
        }),
      ]),
  })

  let action = null
  if (retryMutation.isPending) {
    action = <PendingSlot label="Retrying…" />
  } else if (outcomeInFlight(outcome)) {
    action = <PendingSlot label="Creating key…" />
  } else if (outcome.kind === "added" && outcome.status === "failed") {
    const membershipId = outcome.membershipId
    action = (
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="h-7 w-7"
            aria-label={`Retry the key for ${label}`}
            onClick={() => retryMutation.mutate(membershipId)}
          >
            <RefreshCw className="h-3.5 w-3.5" />
          </Button>
        </TooltipTrigger>
        <TooltipContent side="top" className="text-xs">
          Retry
        </TooltipContent>
      </Tooltip>
    )
  }

  return (
    <ListRow
      status={statusFor(outcome)}
      title={label}
      meta={describe(outcome)}
      flags={
        outcome.kind === "skipped" ? undefined : (
          <AccessBadge access={outcome.access} />
        )
      }
    >
      {action}
    </ListRow>
  )
}
