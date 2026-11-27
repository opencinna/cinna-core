import type { AdminAIKeyRow } from "@/client"
import { Badge } from "@/components/ui/badge"

/**
 * What one key was asked to reach, as the stored setting names it.
 *
 * A label of the setting and nothing more (the plan's claim gate): it never
 * says the key *is* narrowed. Muted on both values — a legacy key with full
 * access is the truth, not a fault, and colour on a passive fact means
 * something is wrong. Nothing for `null`: an absent fact renders nothing.
 *
 * Shared by the Keys table's Type cell and the provision dialog's result rows,
 * so one key reads the same in both lists.
 */
export function AccessBadge({ access }: { access: AdminAIKeyRow["access"] }) {
  if (!access) return null
  return (
    <Badge variant="outline" className="h-5 shrink-0 text-muted-foreground">
      {access === "chat_only" ? "Chat only" : "Full access"}
    </Badge>
  )
}
