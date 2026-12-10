/** The fields of a catalog item the add-picker searches over. */
export interface BundleSearchFields {
  display_name: string
  id: string
  publisher?: { display_name?: string | null } | null
}

/**
 * Case-insensitive substring match of `query` over a bundle's display name,
 * its `id` and its publisher's display name. A blank query keeps everything.
 * Order is preserved.
 */
export function filterBundles<T extends BundleSearchFields>(
  bundles: readonly T[],
  query: string,
): T[] {
  const needle = query.trim().toLowerCase()
  if (!needle) return [...bundles]
  return bundles.filter(
    (b) =>
      b.display_name.toLowerCase().includes(needle) ||
      b.id.toLowerCase().includes(needle) ||
      (b.publisher?.display_name ?? "").toLowerCase().includes(needle),
  )
}
