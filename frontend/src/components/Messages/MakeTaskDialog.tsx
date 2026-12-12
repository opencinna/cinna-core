import { useMutation, useQueryClient } from "@tanstack/react-query"
import { useNavigate } from "@tanstack/react-router"
import { useState } from "react"

import { ApiError, UserMessagesService } from "@/client"
import { AgentSelectorList } from "@/components/Common/AgentSelectorDialog"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Label } from "@/components/ui/label"
import { LoadingButton } from "@/components/ui/loading-button"
import useCustomToast from "@/hooks/useCustomToast"
import { ActionErrorAlert } from "./ActionErrorAlert"
import { handOffErrorText } from "./handOffErrors"
import { invalidateUserMessages } from "./messageQueries"

/**
 * S11 — a Backlog task for one of the user's agents, made from a received
 * message. It never runs from here. Mount it only while open.
 */
export function MakeTaskDialog({
  messageId,
  onClose,
}: {
  messageId: string
  onClose: () => void
}) {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const { showSuccessToast } = useCustomToast()
  const [agentId, setAgentId] = useState("")
  const [errorText, setErrorText] = useState<string | null>(null)

  const create = useMutation({
    mutationFn: () =>
      UserMessagesService.makeTaskFromUserMessage({
        messageId,
        requestBody: { agent_id: agentId },
      }),
    onSuccess: (task) => {
      void invalidateUserMessages(queryClient)
      void queryClient.invalidateQueries({ queryKey: ["tasks"] })
      showSuccessToast("Task created in Backlog", {
        action: {
          label: "Open task",
          onClick: () =>
            void navigate({ to: "/task/$taskId", params: { taskId: task.id } }),
        },
      })
      onClose()
    },
    onError: (error) => {
      setErrorText(handOffErrorText(error, "create"))
      if (
        error instanceof ApiError &&
        (error.body as { detail?: unknown } | undefined)?.detail ===
          "agent_not_found"
      ) {
        setAgentId("")
      }
    },
  })

  return (
    <Dialog
      open
      onOpenChange={(next) => !next && !create.isPending && onClose()}
    >
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>Make a task</DialogTitle>
          <DialogDescription>
            Creates a task in Backlog with this message and its files. It won't
            run until you start it, and you'll confirm that first.
          </DialogDescription>
        </DialogHeader>

        <div className="min-w-0 space-y-4">
          <div className="space-y-2">
            <Label>Agent</Label>
            <AgentSelectorList
              mode="single"
              selectedAgentId={agentId || null}
              onSelect={(id) => {
                setAgentId(id)
                setErrorText(null)
              }}
              placeholder="Choose an agent"
              disabled={create.isPending}
            />
          </div>
          {errorText && <ActionErrorAlert text={errorText} />}
        </div>

        <DialogFooter>
          <Button variant="ghost" disabled={create.isPending} onClick={onClose}>
            Cancel
          </Button>
          <LoadingButton
            loading={create.isPending}
            disabled={!agentId}
            onClick={() => {
              setErrorText(null)
              create.mutate()
            }}
          >
            {create.isPending ? "Creating…" : "Create task"}
          </LoadingButton>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
