import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { LoadingButton } from "@/components/ui/loading-button"

import { SecretFilenameField } from "./SecretFilenameField"
import { useSecretFileWrite } from "./useSecretFileWrite"

interface RenameSecretFileDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  credentialId: string
  currentFilename: string
}

/**
 * S5 — change the name agents find the file by, without re-uploading: sends
 * `credential_data: {filename}` only and the server keeps the stored bytes.
 */
export function RenameSecretFileDialog({
  open,
  onOpenChange,
  credentialId,
  currentFilename,
}: RenameSecretFileDialogProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {open && (
        <RenameSecretFileBody
          credentialId={credentialId}
          currentFilename={currentFilename}
          onClose={() => onOpenChange(false)}
        />
      )}
    </Dialog>
  )
}

function RenameSecretFileBody({
  credentialId,
  currentFilename,
  onClose,
}: {
  credentialId: string
  currentFilename: string
  onClose: () => void
}) {
  const write = useSecretFileWrite({
    credentialId,
    initialFilename: currentFilename,
    filenameFromPick: false,
    successMessage: "File renamed",
    onSuccess: onClose,
  })
  const unchanged = write.filename === currentFilename
  const blockWhilePending = (e: Event) => {
    if (write.isPending) e.preventDefault()
  }
  return (
    <DialogContent
      className="sm:max-w-md max-h-[85vh] overflow-y-auto overflow-x-hidden [&>*]:min-w-0"
      onEscapeKeyDown={blockWhilePending}
      onInteractOutside={blockWhilePending}
      showCloseButton={!write.isPending}
    >
      <form
        className="space-y-4"
        onSubmit={(e) => {
          e.preventDefault()
          if (!unchanged && write.isSendable) write.submit()
        }}
      >
        <DialogHeader>
          <DialogTitle>Rename file</DialogTitle>
          <DialogDescription>
            Agents that look the file up by name need the new name after their
            next sync.
          </DialogDescription>
        </DialogHeader>
        <SecretFilenameField
          value={write.filename}
          onChange={write.setFilename}
          error={write.filenameError}
          disabled={write.isPending}
        />
        <DialogFooter>
          <Button
            type="button"
            variant="outline"
            onClick={onClose}
            disabled={write.isPending}
          >
            Cancel
          </Button>
          <LoadingButton
            type="submit"
            loading={write.isPending}
            disabled={unchanged || !write.isSendable}
          >
            {write.isPending ? "Renaming…" : "Rename"}
          </LoadingButton>
        </DialogFooter>
      </form>
    </DialogContent>
  )
}
