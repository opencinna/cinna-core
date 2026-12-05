import type { PluginCredentialSlot } from "@/client"

/** A plugin's effective credential slot, with every place that declared it. */
export interface MergedCredentialSlot {
  slot: string
  type: string
  description: string | null
  /** `"plugin"` or `"skill:<name>"`, in declaration order. */
  sources: string[]
}

/**
 * The plugin's effective slots, deduped on `(type, slot)`: the client twin of
 * `merged_credential_slots` (`services/plugins/plugin_credential_slots.py`).
 * The first declaration wins (the plugin manifest comes first), a later one
 * only fills a missing description, and every source is kept. The entries
 * table counts this list and the plugin page lists it, so the two agree.
 */
export function mergeCredentialSlots(
  credentials: PluginCredentialSlot[] | null | undefined,
): MergedCredentialSlot[] {
  const merged: MergedCredentialSlot[] = []
  const seen = new Map<string, MergedCredentialSlot>()
  for (const item of credentials ?? []) {
    const key = `${item.type}\u0000${item.slot}`
    const source = item.source || "plugin"
    const kept = seen.get(key)
    if (kept) {
      if (!kept.description && item.description) {
        kept.description = item.description
      }
      if (!kept.sources.includes(source)) kept.sources.push(source)
      continue
    }
    const next: MergedCredentialSlot = {
      slot: item.slot,
      type: item.type,
      description: item.description || null,
      sources: [source],
    }
    seen.set(key, next)
    merged.push(next)
  }
  return merged
}

/** "Declared by the plugin manifest" / "Declared by skill `<name>`". */
export function credentialSourceFact(source: string): string {
  if (source.startsWith("skill:")) {
    return `Declared by skill ${source.slice("skill:".length)}`
  }
  return "Declared by the plugin manifest"
}
