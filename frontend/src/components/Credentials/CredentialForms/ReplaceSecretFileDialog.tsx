import { useRef } from "react"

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
import { formatBytes } from "@/utils/format"

import type { StoredSecretFile } from "./SecretFileCard"
import { SecretFilenameField } from "./SecretFilenameField"
import { SecretFilePicker } from "./SecretFilePicker"
import { useSecretFileWrite } from "./useSecretFileWrite"

interface ReplaceSecretFileDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  credentialId: string
  stored: StoredSecretFile
}

/**
 * S4 — swap the stored bytes. The filename stays the current one unless the
 * user edits it: readers resolve the file by name, so a replace must not
 * silently rename it to the picked file's basename.
 */
export function ReplaceSecretFileDialog({
  open,
  onOpenChange,
  credentialId,
  stored,
}: ReplaceSecretFileDialogProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {/* The body is its own component so it mounts per open: every open
          starts from no pick and the current filename. */}
      {open && (
        <ReplaceSecretFileBody
          credentialId={credentialId}
          stored={stored}
          onClose={() => onOpenChange(false)}
        />
      )}
    </Dialog>
  )
}

function ReplaceSecretFileBody({
  credentialId,
  stored,
  onClose,
}: {
  credentialId: string
  stored: StoredSecretFile
  onClose: () => void
}) {
  const filenameInput = useRef<HTMLInputElement>(null)
  const write = useSecretFileWrite({
    credentialId,
    initialFilename: stored.filename,
    filenameFromPick: false,
    successMessage: "File replaced",
    onSuccess: onClose,
  })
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
          if (write.file && write.isSendable) write.submit()
        }}
      >
        <DialogHeader>
          <DialogTitle>Replace file</DialogTitle>
          <DialogDescription>
            Linked agents get the new file on their next sync. The current file
            is discarded.
          </DialogDescription>
        </DialogHeader>
        <p className="truncate text-sm text-muted-foreground">
          Current: <span className="font-mono">{stored.filename}</span>
          {stored.size !== null && ` · ${formatBytes(stored.size)}`}
        </p>
        <SecretFilePicker
          file={write.file}
          onChange={write.pick}
          error={write.fileError}
          disabled={write.isPending}
          focusAfterPick={filenameInput}
        />
        <SecretFilenameField
          value={write.filename}
          onChange={write.setFilename}
          error={write.filenameError}
          disabled={write.isPending}
          inputRef={filenameInput}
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
            disabled={!write.file || !write.isSendable}
          >
            {write.isPending ? "Replacing…" : "Replace file"}
          </LoadingButton>
        </DialogFooter>
      </form>
    </DialogContent>
  )
}
