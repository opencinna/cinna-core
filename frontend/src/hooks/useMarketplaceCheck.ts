import { useMutation } from "@tanstack/react-query"
import { useCallback, useState } from "react"

import { LlmPluginsService, type MarketplaceCheckResult } from "@/client"
import {
  checkRequestBody,
  type MarketplaceCheckValues,
  normalizeCheckValues,
  sameCheckValues,
} from "@/components/Admin/MarketplaceConnection/connectionValues"

/**
 * One connection check, tied to the values it checked. `result` when the
 * check ran (ok or with problems), `error` when the request itself failed.
 */
export type MarketplaceCheckOutcome =
  | { values: MarketplaceCheckValues; result: MarketplaceCheckResult }
  | { values: MarketplaceCheckValues; error: unknown }

export function checkOutcomeOk(outcome: MarketplaceCheckOutcome): boolean {
  return "result" in outcome && outcome.result.ok
}

/** Problems on screen for an outcome; null when the check didn't run. */
export function checkOutcomeProblemCount(
  outcome: MarketplaceCheckOutcome,
): number | null {
  return "result" in outcome ? (outcome.result.problems ?? []).length : null
}

/**
 * The pre-save connection probe of the Add marketplace dialog (S5) and the
 * Connection dialog (S8).
 *
 * A POST that saves nothing, so it is a mutation and nothing is cached: the
 * hook keeps only the last outcome, and `outcomeFor(values)` returns it only
 * while the form still holds the values it checked. Any edit to url, branch,
 * key or format hides the result; there is no stale result to reuse.
 */
export function useMarketplaceCheck({
  marketplaceId,
  initialOutcome = null,
}: {
  /** A saved marketplace: the check reads its owner's keys. */
  marketplaceId?: string
  /** A result already fetched by the opener (S7 → S8). */
  initialOutcome?: MarketplaceCheckOutcome | null
} = {}) {
  const [outcome, setOutcome] = useState<MarketplaceCheckOutcome | null>(
    initialOutcome,
  )

  const mutation = useMutation({
    mutationKey: ["marketplace-check", marketplaceId ?? "draft"],
    mutationFn: (values: MarketplaceCheckValues) =>
      LlmPluginsService.checkMarketplace({
        requestBody: checkRequestBody(values, marketplaceId),
      }),
  })
  const { mutateAsync } = mutation

  const check = useCallback(
    async (raw: MarketplaceCheckValues): Promise<MarketplaceCheckOutcome> => {
      const values = normalizeCheckValues(raw)
      let next: MarketplaceCheckOutcome
      try {
        next = { values, result: await mutateAsync(values) }
      } catch (error) {
        next = { values, error }
      }
      setOutcome(next)
      return next
    },
    [mutateAsync],
  )

  const outcomeFor = useCallback(
    (values: MarketplaceCheckValues): MarketplaceCheckOutcome | null =>
      outcome && sameCheckValues(outcome.values, values) ? outcome : null,
    [outcome],
  )

  return {
    check,
    outcomeFor,
    isChecking: mutation.isPending,
    reset: () => setOutcome(null),
  }
}
