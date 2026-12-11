import { useState } from "react"

import type { UserMessageListItem } from "@/client"
import { ArtifactConfirmDialog } from "@/components/Artifacts/ArtifactConfirmDialog"
import { useMessageAction } from "./useMessageAction"

interface DeleteMessageDialogProps {
  /** The message to delete; `null` closes the dialog. */
  message: Pick<UserMessageListItem, "id" | "title"> | null
  onClose: () => void
  onDeleted?: () => void
}

/**
 * Speaks only of the caller's copy: what the other person still holds is not
 * ours to say (I1).
 */
export function DeleteMessageDialog({
  message,
  onClose,
  onDeleted,
}: DeleteMessageDialogProps) {
  // Kept while the dialog closes, when there is no message any more.
  const [title, setTitle] = useState("")
  if (message && message.title !== title) setTitle(message.title)

  const action = useMessageAction(message?.id ?? "", null, {
    onSuccess: () => {
      onClose()
      onDeleted?.()
    },
    onGone: onClose,
  })

  return (
    <ArtifactConfirmDialog
      open={message !== null}
      onOpenChange={(open) => {
        if (!open) onClose()
      }}
      title={`Delete “${title}”?`}
      description="This deletes your copy, including its files. You can't undo it."
      actionLabel="Delete message"
      pendingLabel="Deleting…"
      pending={action.isPending}
      onConfirm={() => action.mutate("delete")}
    />
  )
}
