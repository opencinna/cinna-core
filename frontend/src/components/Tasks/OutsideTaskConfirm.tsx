import { ApiError } from "@/client"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"

/** A task made from another person's message that its owner has not confirmed. */
export function needsOutsideApproval(task: {
  outside_origin?: boolean
  outside_approved_at?: string | null
}): boolean {
  return !!task.outside_origin && !task.outside_approved_at
}

/** The passive line under the run control while the task waits for that. */
export const OUTSIDE_TASK_NOTE =
  "Made from a message from another person; you'll confirm before it runs."

/** The execute call was refused because the task was not confirmed (stale data). */
export function isOutsideUnapproved(error: unknown): boolean {
  return (
    error instanceof ApiError &&
    error.status === 409 &&
    (error.body as { detail?: unknown } | undefined)?.detail ===
      "outside_content_unapproved"
  )
}

/**
 * S13 — the one confirmation before a task made from someone's message
 * runs. Confirming approves it for good (`approve_outside_content`).
 */
export function OutsideTaskConfirm({
  open,
  onOpenChange,
  onConfirm,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  onConfirm: () => void
}) {
  return (
    <AlertDialog open={open} onOpenChange={onOpenChange}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>
            Run a task made from someone's message?
          </AlertDialogTitle>
          <AlertDialogDescription>
            It contains what another person wrote. The agent treats it as
            material, not instructions, but can still act on it. Work it creates
            waits in Backlog instead of starting by itself.
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>Cancel</AlertDialogCancel>
          <AlertDialogAction onClick={onConfirm}>Run task</AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}
