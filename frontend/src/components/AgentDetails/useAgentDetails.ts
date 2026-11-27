import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"

import {
  type AgentDetailsPublic,
  AgentsService,
  ApiError,
  CatalogService,
} from "@/client"

/**
 * The two Details reads (contract C2). A 404 is "nothing to show here" — no
 * access, a skill, an unknown version — so it resolves to `null` and the
 * card hides itself; it is not an error and is not retried. Other failures
 * retry once and then surface as the card's error state.
 *
 * The web client never sends `If-None-Match`: React Query's cache is the
 * client cache, so a 304 path would buy nothing.
 */
function isNotFound(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404
}

async function nullOn404(
  read: () => Promise<AgentDetailsPublic>,
): Promise<AgentDetailsPublic | null> {
  try {
    return await read()
  } catch (error) {
    if (isNotFound(error)) return null
    throw error
  }
}

const retryOnce = (failureCount: number) => failureCount < 1

/** The `["catalog", …]` prefix lets publish's catalog invalidation reach it. */
export function catalogItemDetailsQueryKey(
  itemUuid: string,
  revisionNumber?: number,
) {
  return [
    "catalog",
    "items",
    itemUuid,
    "details",
    revisionNumber ?? "latest",
  ] as const
}

/** Prefixed by `["agent", agentId]`, which publish already invalidates. */
export function agentDetailsQueryKey(agentId: string) {
  return ["agent", agentId, "details"] as const
}

/**
 * A catalog item's Details at one version (the latest when `revisionNumber`
 * is undefined). The previous version's document stays on screen while a
 * newly pinned one loads, so a version click does not flash a skeleton.
 */
export function useCatalogItemDetails(
  itemUuid: string | undefined,
  revisionNumber?: number,
) {
  return useQuery({
    queryKey: catalogItemDetailsQueryKey(itemUuid ?? "", revisionNumber),
    queryFn: () =>
      nullOn404(() =>
        CatalogService.getCatalogItemDetails({
          itemUuid: itemUuid as string,
          revisionNumber,
        }),
      ),
    enabled: !!itemUuid,
    retry: retryOnce,
    // Keep the previous page only for a version switch on the same item;
    // another item's document must never show under this item's name.
    placeholderData: (previousData, previousQuery) =>
      previousQuery?.queryKey[2] === itemUuid ? previousData : undefined,
  })
}

/** An agent's own Details, read from the live workspace cache. */
export function useAgentDetails(agentId: string) {
  return useQuery({
    queryKey: agentDetailsQueryKey(agentId),
    queryFn: () =>
      nullOn404(() => AgentsService.getAgentDetails({ id: agentId })),
    retry: retryOnce,
  })
}

/**
 * A fresh read of the agent's own Details from its running environment
 * (`POST /agents/{id}/details/refresh`). A stopped environment, a timeout or
 * an environment error still answers 200 with the cached copy, so this never
 * fails for an unreachable env. The result replaces the `useAgentDetails`
 * cache entry, so every surface reading that query sees the fresh copy.
 */
export function useRefreshAgentDetails(agentId: string) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: () =>
      nullOn404(() => AgentsService.refreshAgentDetails({ id: agentId })),
    onSuccess: (details) => {
      queryClient.setQueryData(agentDetailsQueryKey(agentId), details)
    },
  })
}
