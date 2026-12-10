import {
  useIsMutating,
  useMutation,
  useQueryClient,
} from "@tanstack/react-query"

import { LlmPluginsService } from "@/client"
import useCustomToast from "@/hooks/useCustomToast"

/**
 * The entries query family for one marketplace (Plugins tab). Sync and the
 * tab's Retry invalidate the prefix; filter, search and page ride after it.
 */
export const marketplaceEntriesKey = (marketplaceId: string) =>
  ["marketplace-entries", marketplaceId] as const

/** Mutation keys, so a list row can read a write in flight on its marketplace. */
export const marketplaceSyncKey = (marketplaceId: string) =>
  ["marketplace-sync", marketplaceId] as const
export const marketplaceDeleteKey = (marketplaceId: string) =>
  ["marketplace-delete", marketplaceId] as const

/** The write in flight on a marketplace, named for the row's spinner. */
export function useMarketplaceRowPending(marketplaceId: string): string | null {
  const deleting = useIsMutating({
    mutationKey: marketplaceDeleteKey(marketplaceId),
  })
  const syncing = useIsMutating({
    mutationKey: marketplaceSyncKey(marketplaceId),
  })
  if (deleting > 0) return "Deleting…"
  if (syncing > 0) return "Syncing…"
  return null
}

/**
 * "Sync this marketplace" — the one mutation, for all three places that offer
 * it.
 *
 * Three call sites offer the same verb: the detail page's Configuration tab,
 * the detail page's header menu, and the row menu on the marketplaces list.
 * Each used to carry its own `onSuccess`, and the three had already drifted to
 * three different invalidation sets — the Configuration tab's button (the one
 * the entries table's two empty panels send the admin to) refreshed only the
 * marketplace record, so a re-sync of an already-connected marketplace left
 * the entries table showing the previous sync's Supported reasons and Skills
 * counts until a full page reload. Only the *first* sync appeared to work, and
 * by accident: `status` flipping `pending → connected` mounted the entries
 * query for the first time.
 *
 * So the invalidation set lives here rather than at any call site. One sync
 * moves three readers, and every one of them is a projection of the rows that
 * sync just rewrote:
 *
 * - `["marketplace", id]` — the record itself: status, `last_sync_at`,
 *   `sync_commit_hash`, `plugin_count`.
 * - `["marketplace-entries", id]` — the entries list. Keyed with filter,
 *   search and page after the id, which prefix-matching covers.
 * - `["marketplaces"]` — the admin list, which prints each marketplace's
 *   status and plugin count.
 */
export function useMarketplaceSync(marketplaceId: string) {
  const queryClient = useQueryClient()
  const { showSuccessToast, showErrorToast } = useCustomToast()

  return useMutation({
    mutationKey: marketplaceSyncKey(marketplaceId),
    mutationFn: () => LlmPluginsService.syncMarketplace({ marketplaceId }),
    onSuccess: () => {
      showSuccessToast("Marketplace synced successfully")
      queryClient.invalidateQueries({
        queryKey: ["marketplace", marketplaceId],
      })
      queryClient.invalidateQueries({
        queryKey: marketplaceEntriesKey(marketplaceId),
      })
      queryClient.invalidateQueries({ queryKey: ["marketplaces"] })
    },
    onError: (error) => {
      showErrorToast(error.message || "Failed to sync marketplace")
    },
  })
}
