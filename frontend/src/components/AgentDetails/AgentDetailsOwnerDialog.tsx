import { Loader2 } from "lucide-react"
import { useEffect, useRef, useState } from "react"

import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Skeleton } from "@/components/ui/skeleton"

import { AgentDetailsBody } from "./AgentDetailsBody"
import type { AgentDetailsShown } from "./AgentDetailsView"
import { useRefreshAgentDetails } from "./useAgentDetails"

interface AgentDetailsOwnerDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  agentId: string
  agentName: string
}

/**
 * The owner's Details of their own agent, opened from the settings
 * Information card. Every open asks the agent's environment for the latest
 * copy, so it shows what the workspace holds now, not the last pulled cache.
 * The publisher's page and the platform summary behind the usual switch when
 * the agent has a custom page; the summary alone, with a hint to ask the
 * building agent for one, when it has none.
 */
export function AgentDetailsOwnerDialog({
  open,
  onOpenChange,
  agentId,
  agentName,
}: AgentDetailsOwnerDialogProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-4xl max-h-[85vh] overflow-y-auto overflow-x-hidden [&>*]:min-w-0">
        <DialogHeader>
          <DialogTitle>Details</DialogTitle>
          <DialogDescription className="break-words">
            What people see on the install page, read from the agent's current
            workspace.
          </DialogDescription>
        </DialogHeader>
        {/* Mounted only while open, so the fresh read starts on every open
            instead of when the tab mounts. */}
        <OwnerDetailsBody agentId={agentId} agentName={agentName} />
      </DialogContent>
    </Dialog>
  )
}

function OwnerDetailsBody({
  agentId,
  agentName,
}: {
  agentId: string
  agentName: string
}) {
  const refresh = useRefreshAgentDetails(agentId)
  const [shown, setShown] = useState<AgentDetailsShown>("custom")
  const { mutate } = refresh

  // One read per open; the ref keeps StrictMode's double effect from sending
  // a second request.
  const started = useRef(false)
  useEffect(() => {
    if (started.current) return
    started.current = true
    mutate()
  }, [mutate])

  // A cached copy is not shown while the fresh read runs: the owner opened
  // this to see the latest, and the read can take a few seconds.
  if (refresh.isPending || refresh.isIdle) {
    return (
      <div className="space-y-3">
        <p className="flex items-center gap-2 text-sm text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" />
          Reading the latest from the workspace…
        </p>
        <Skeleton className="h-[320px] w-full rounded-md" />
      </div>
    )
  }
  if (refresh.isError) {
    return (
      <QueryErrorAlert
        error={refresh.error}
        fallback="Couldn't load the details"
        onRetry={() => mutate()}
      />
    )
  }
  const details = refresh.data
  if (!details) {
    return (
      <p className="text-sm text-muted-foreground">
        No Details page is available for {agentName}.
      </p>
    )
  }
  return (
    <div className="space-y-3">
      <AgentDetailsBody
        details={details}
        shown={shown}
        onShownChange={setShown}
        size="expanded"
        subjectName={agentName}
      />
      {details.source === "generated" && (
        <p className="text-sm text-muted-foreground break-words">
          This page is generated from the agent's settings. For a custom Details
          page, ask the building agent to create one.
        </p>
      )}
    </div>
  )
}
