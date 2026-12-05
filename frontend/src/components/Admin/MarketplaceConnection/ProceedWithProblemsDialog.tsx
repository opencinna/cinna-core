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
import { problemCountLabel } from "./connectionValues"

/**
 * The explicit override of S5 / S8: storing a marketplace whose check found
 * problems (or did not run) takes a second, deliberate "… anyway".
 */
export function ProceedWithProblemsDialog({
  open,
  onOpenChange,
  verb,
  problemCount,
  onConfirm,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** "Add" or "Save". */
  verb: string
  /** null when the check request itself failed. */
  problemCount: number | null
  onConfirm: () => void
}) {
  return (
    <AlertDialog open={open} onOpenChange={onOpenChange}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>
            {problemCount === null
              ? `${verb} without a connection check?`
              : `${verb} with ${problemCountLabel(problemCount)}?`}
          </AlertDialogTitle>
          <AlertDialogDescription>
            {problemCount === null
              ? "The check didn't run, so it is unknown whether core can read this repository."
              : "Syncing this marketplace will likely fail until the problems are fixed."}
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>Keep editing</AlertDialogCancel>
          <AlertDialogAction onClick={onConfirm}>
            {verb} anyway
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}
