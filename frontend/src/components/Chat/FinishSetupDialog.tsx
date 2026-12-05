import { useIsMutating } from "@tanstack/react-query"
import { Link } from "@tanstack/react-router"
import { KeyRound } from "lucide-react"

import type { AddonPublic } from "@/client"
import { ListRowGroup } from "@/components/Common/ListRow"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  AUTHORIZE_MUTATION_KEY,
  FinishSetupSlotRow,
} from "./FinishSetupSlotRow"

interface FinishSetupDialogProps {
  agentId: string
  /** Installed marketplace plugins with unusable slots, in addon order. */
  addons: AddonPublic[]
  open: boolean
  onOpenChange: (open: boolean) => void
}

/**
 * "Fix what keeps a plugin I just added from working" — S11, opened from the
 * chat's Finish setup strip. The `SkillInstallSetupPanel` shape (header, slot
 * rows, Done + the Credentials tab link) with one inline fix per OAuth slot.
 * A fixed slot leaves the list on refetch; the host closes the dialog when the
 * last one goes.
 */
export function FinishSetupDialog({
  agentId,
  addons,
  open,
  onOpenChange,
}: FinishSetupDialogProps) {
  const grouped = addons.length > 1
  // Closing mid-authorize would open the sign-in popup over a gone dialog.
  const authorizing = useIsMutating({ mutationKey: AUTHORIZE_MUTATION_KEY }) > 0

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next && authorizing) return
        onOpenChange(next)
      }}
    >
      <DialogContent
        className="max-h-[85vh] overflow-y-auto overflow-x-hidden sm:max-w-lg [&>*]:min-w-0"
        // The first row control may carry a tooltip (R18): focus the body.
        onOpenAutoFocus={(event) => {
          event.preventDefault()
          ;(event.currentTarget as HTMLElement | null)?.focus()
        }}
      >
        <DialogHeader>
          <DialogTitle className="flex min-w-0 items-center gap-2">
            <KeyRound className="h-5 w-5 shrink-0" />
            Finish setup
          </DialogTitle>
          <DialogDescription className="break-words">
            These credentials need you before{" "}
            {grouped ? "the plugins" : "the plugin"} can use them.
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-4">
          {addons.map((addon) => (
            <section key={addon.key} className="space-y-1.5">
              {grouped && (
                <h3 className="truncate text-sm font-medium">
                  {addon.display_name}
                </h3>
              )}
              <ListRowGroup>
                {(addon.credential_issues ?? []).map((issue) => (
                  <FinishSetupSlotRow
                    key={`${issue.type}:${issue.slot}`}
                    agentId={agentId}
                    issue={issue}
                  />
                ))}
              </ListRowGroup>
            </section>
          ))}
        </div>

        <DialogFooter>
          <Button
            type="button"
            variant="outline"
            onClick={() => onOpenChange(false)}
          >
            Done
          </Button>
          <Button asChild>
            <Link
              to="/agent/$agentId"
              params={{ agentId }}
              hash="credentials"
              onClick={() => onOpenChange(false)}
            >
              Open the Credentials tab
            </Link>
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
