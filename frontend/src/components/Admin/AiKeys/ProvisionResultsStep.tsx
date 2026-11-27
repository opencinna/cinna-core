import { useQuery } from "@tanstack/react-query"
import { useMemo } from "react"

import {
  type AdminAIKeyRow,
  AdminAiKeysService,
  type AIProviderGrantResult,
} from "@/client"
import { ListRowGroup } from "@/components/Common/ListRow"
import type { UserAllowlistSelectedItem } from "@/components/Common/UserAllowlistPicker"
import { Button } from "@/components/ui/button"
import { AI_KEYS_QUERY_PREFIX } from "./aiKeys"
import {
  outcomeInFlight,
  outcomeReady,
  type ProvisionOutcome,
  ProvisionResultRow,
} from "./ProvisionResultRow"

interface ProvisionResultsStepProps {
  /** Whether the Provider creates keys (its rows then move). */
  minted: boolean
  /** The people as picked, in picker order — the rows never reorder. */
  people: UserAllowlistSelectedItem[]
  result: AIProviderGrantResult
  enabled: boolean
}

function byMembership(rows: AdminAIKeyRow[] | undefined) {
  return new Map((rows ?? []).map((row) => [row.membership_id ?? "", row]))
}

function outcomesFrom(
  result: AIProviderGrantResult,
  live: Map<string, AdminAIKeyRow>,
): Map<string, ProvisionOutcome> {
  const outcomes = new Map<string, ProvisionOutcome>()
  const fromMember = (
    kind: "added" | "already",
    member: NonNullable<AIProviderGrantResult["added"]>[number],
  ): ProvisionOutcome => {
    const row = live.get(member.membership_id)
    return {
      kind,
      membershipId: member.membership_id,
      status: row?.provisioning_status ?? member.provisioning_status,
      error: row?.provision_error ?? null,
      access: row?.access ?? null,
    }
  }
  for (const member of result.added ?? []) {
    outcomes.set(member.user_id, fromMember("added", member))
  }
  for (const member of result.already_members ?? []) {
    outcomes.set(member.user_id, fromMember("already", member))
  }
  for (const skip of result.skipped ?? []) {
    outcomes.set(skip.user_id, { kind: "skipped", reason: skip.reason })
  }
  return outcomes
}

/**
 * Step 3: each person's key, live.
 *
 * Statuses for a minted grant come from the keys list filtered to the grant's
 * memberships, under a key inside `AI_KEYS_QUERY_PREFIX` — so the page's
 * `ai_key_provisioning_updated` subscription refetches it — with the Keys
 * tab's 10 s poll as the fallback while anything is in flight. A fixed-key
 * grant is settled by the time it returns, so it renders from the response.
 */
export function ProvisionResultsStep({
  minted,
  people,
  result,
  enabled,
}: ProvisionResultsStepProps) {
  const membershipIds = result.membership_ids ?? []
  const keysQuery = useQuery({
    queryKey: [...AI_KEYS_QUERY_PREFIX, "grant", membershipIds],
    queryFn: () =>
      AdminAiKeysService.listAiKeys({
        membershipId: membershipIds,
        limit: Math.max(membershipIds.length, 1),
      }),
    enabled: enabled && minted && membershipIds.length > 0,
    refetchInterval: (query) =>
      [
        ...outcomesFrom(result, byMembership(query.state.data?.data)).values(),
      ].some(outcomeInFlight)
        ? 10_000
        : false,
  })

  const live = useMemo(
    () => byMembership(keysQuery.data?.data),
    [keysQuery.data],
  )
  const outcomes = outcomesFrom(result, live)
  const rows = people.flatMap((person) => {
    const outcome = outcomes.get(person.userId)
    return outcome
      ? [
          {
            label: person.fallbackLabel || person.userId,
            outcome,
            id: person.userId,
          },
        ]
      : []
  })

  const ready = rows.filter((row) => outcomeReady(row.outcome)).length
  const failed = rows.filter(
    (row) => row.outcome.kind === "added" && row.outcome.status === "failed",
  ).length
  const notAdded = rows.filter((row) => row.outcome.kind === "skipped").length

  return (
    <div className="space-y-3 py-2">
      <div className="space-y-1">
        <p className="text-sm" aria-live="polite">
          {ready} of {rows.length} ready
          {failed > 0 && ` · ${failed} failed`}
          {notAdded > 0 && ` · ${notAdded} not added`}
        </p>
        {keysQuery.isError && (
          <p className="text-xs text-destructive">
            Couldn't refresh the statuses.{" "}
            <Button
              type="button"
              variant="link"
              className="h-auto p-0 text-xs"
              onClick={() => void keysQuery.refetch()}
            >
              Retry
            </Button>
          </p>
        )}
      </div>
      <div className="max-h-[40vh] overflow-y-auto pr-2">
        <ListRowGroup className="mx-0">
          {rows.map((row) => (
            <ProvisionResultRow
              key={row.id}
              label={row.label}
              outcome={row.outcome}
            />
          ))}
        </ListRowGroup>
      </div>
    </div>
  )
}
