import { useQuery } from "@tanstack/react-query"
import { KeyRound } from "lucide-react"
import { useEffect, useMemo, useRef, useState } from "react"

import {
  type AddonPublic,
  type AgentAddonsPublic,
  AgentsService,
} from "@/client"
import { Button } from "@/components/ui/button"
import useCustomToast from "@/hooks/useCustomToast"
import { addonsQueryKey } from "@/utils/addons"
import { FinishSetupDialog } from "./FinishSetupDialog"

/**
 * Installed marketplace plugins this user manages whose credential slots are
 * not usable yet. Catalog skills are left out: their install dialog and the
 * Addons tab already carry their setup.
 */
function addonsNeedingSetup(
  data: AgentAddonsPublic | undefined,
): AddonPublic[] {
  return (data?.addons ?? []).filter(
    (addon) =>
      addon.source === "marketplace" &&
      !!addon.link &&
      addon.can_manage &&
      (addon.credential_issues?.length ?? 0) > 0,
  )
}

function stripSentence(addons: AddonPublic[]): string {
  const count = addons.reduce(
    (sum, addon) => sum + (addon.credential_issues?.length ?? 0),
    0,
  )
  if (addons.length === 1) {
    return count === 1
      ? `${addons[0].display_name} needs 1 credential before it works`
      : `${addons[0].display_name} needs ${count} credentials before it works`
  }
  return `${count} credentials need setup for ${addons.length} addons`
}

/**
 * "A plugin I just added cannot work yet" — S10: one line above the chat
 * input while any installed marketplace plugin has an unfilled credential
 * slot, with the one way to fix it. Not dismissable; it goes when the issues
 * do. Advisory: loading, an error or no issues render nothing.
 */
export function FinishSetupStrip({ agentId }: { agentId: string }) {
  const { showSuccessToast } = useCustomToast()
  const [open, setOpen] = useState(false)

  const { data } = useQuery({
    queryKey: addonsQueryKey(agentId),
    queryFn: () => AgentsService.getAgentAddons({ agentId }),
  })
  const addons = useMemo(() => addonsNeedingSetup(data), [data])

  // While the dialog is open, a plugin that leaves the list is ready: say so,
  // and close once none is left. The toast helper is a new function every
  // render, so the effect reads it through a ref and runs on data only.
  const toastReady = useRef(showSuccessToast)
  toastReady.current = showSuccessToast
  const previous = useRef<Map<string, string>>(new Map())
  useEffect(() => {
    if (!data) return
    const current = new Map(
      addons.map((addon) => [addon.key, addon.display_name]),
    )
    if (open) {
      for (const [key, name] of previous.current) {
        if (!current.has(key)) toastReady.current(`${name} is ready`)
      }
      if (current.size === 0) setOpen(false)
    }
    previous.current = current
  }, [data, addons, open])

  return (
    <>
      {addons.length > 0 && (
        <div className="flex items-center gap-2 border-t bg-muted/50 px-4 py-2 text-sm">
          <KeyRound className="h-4 w-4 shrink-0 text-warning" />
          <span className="min-w-0 flex-1 truncate">
            {stripSentence(addons)}
          </span>
          <Button
            size="sm"
            variant="outline"
            className="shrink-0"
            onClick={() => setOpen(true)}
          >
            Finish setup
          </Button>
        </div>
      )}
      <FinishSetupDialog
        agentId={agentId}
        addons={addons}
        open={open}
        onOpenChange={setOpen}
      />
    </>
  )
}
