import type { AgentDetailsPublic } from "@/client"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"

import { AgentDetailsBody } from "./AgentDetailsBody"
import type { AgentDetailsShown } from "./AgentDetailsView"

interface AgentDetailsExpandDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  details: AgentDetailsPublic
  shown: AgentDetailsShown
  onShownChange: (shown: AgentDetailsShown) => void
  subjectName: string
}

/**
 * S5 — the Details document at reading size. On a narrow install page the
 * card's pane is a keyhole onto someone's page; growing the card in place
 * would push the credentials down, so it is a read-only dialog. The pane
 * scrolls (`h-[70vh]`), never the dialog. The segment the card shows is the
 * one the dialog opens on, and a change here carries back to the card.
 * Opens nothing further.
 */
export function AgentDetailsExpandDialog({
  open,
  onOpenChange,
  details,
  shown,
  onShownChange,
  subjectName,
}: AgentDetailsExpandDialogProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-4xl max-h-[85vh] overflow-y-auto overflow-x-hidden [&>*]:min-w-0">
        <DialogHeader>
          <DialogTitle>Details</DialogTitle>
          <DialogDescription className="break-words">
            {subjectName}
          </DialogDescription>
        </DialogHeader>
        <AgentDetailsBody
          details={details}
          shown={shown}
          onShownChange={onShownChange}
          size="expanded"
          subjectName={subjectName}
        />
      </DialogContent>
    </Dialog>
  )
}
