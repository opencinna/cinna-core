import { FileKey, Pencil, Upload } from "lucide-react"
import { useRef, useState } from "react"

import type { CredentialWithData } from "@/client"
import {
  CopyValueButton,
  Fact,
} from "@/components/Admin/MarketplacePlugin/PluginFacts"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { LoadingButton } from "@/components/ui/loading-button"
import { formatBytes } from "@/utils/format"

import { RenameSecretFileDialog } from "./RenameSecretFileDialog"
import { ReplaceSecretFileDialog } from "./ReplaceSecretFileDialog"
import { SecretFilenameField } from "./SecretFilenameField"
import { SecretFilePicker } from "./SecretFilePicker"
import { useSecretFileWrite } from "./useSecretFileWrite"

/** What `GET /credentials/{id}/with-data` returns for a `file` credential. */
export interface StoredSecretFile {
  filename: string
  size: number | null
  sha256: string
  mimeType: string
}

export function storedSecretFile(
  credential: CredentialWithData,
): StoredSecretFile | null {
  const data = (credential.credential_data ?? {}) as Record<string, unknown>
  const text = (key: string) =>
    typeof data[key] === "string" ? (data[key] as string) : ""
  const filename = text("filename")
  if (!filename) return null
  return {
    filename,
    size: typeof data.size === "number" ? data.size : null,
    sha256: text("sha256"),
    mimeType: text("mime_type"),
  }
}

/** "12.4 KB (12,693 bytes)" — the size with its exact count. */
export function secretFileSizeLabel(size: number): string {
  return `${formatBytes(size)} (${size.toLocaleString()} bytes)`
}

function shortHash(hash: string): string {
  return hash.length > 20 ? `${hash.slice(0, 12)}…${hash.slice(-4)}` : hash
}

/**
 * S2 — the Secret file card on a `file` credential's page. Empty: upload the
 * first file. Filled: which file is stored (name, size, SHA-256, media type,
 * never the content) and the Replace / Rename dialogs.
 */
export function SecretFileCard({
  credential,
}: {
  credential: CredentialWithData
}) {
  const stored = storedSecretFile(credential)
  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="flex items-center gap-2 min-w-0">
          <FileKey className="h-5 w-5 shrink-0" />
          Secret file
        </CardTitle>
        <CardDescription>
          Written into each linked agent's environment. The content is encrypted
          and never shown here.
        </CardDescription>
      </CardHeader>
      <CardContent>
        {stored ? (
          <StoredSecretFileFacts credentialId={credential.id} stored={stored} />
        ) : (
          <FirstSecretFileUpload
            credentialId={credential.id}
            isPlaceholder={!!credential.is_placeholder}
          />
        )}
      </CardContent>
    </Card>
  )
}

function FirstSecretFileUpload({
  credentialId,
  isPlaceholder,
}: {
  credentialId: string
  isPlaceholder: boolean
}) {
  const filenameInput = useRef<HTMLInputElement>(null)
  const write = useSecretFileWrite({
    credentialId,
    initialFilename: "",
    filenameFromPick: true,
    successMessage: "File uploaded",
  })
  return (
    <form
      className="space-y-4"
      onSubmit={(e) => {
        e.preventDefault()
        if (write.file && write.isSendable) write.submit()
      }}
    >
      <p className="text-sm text-muted-foreground">
        {isPlaceholder
          ? "Added by a bundle install. Upload your own copy of the file; the publisher's file is never shared."
          : "No file yet. Upload the file your agents should read."}
      </p>
      <SecretFilePicker
        file={write.file}
        onChange={write.pick}
        error={write.fileError}
        disabled={write.isPending}
        focusAfterPick={filenameInput}
      />
      {write.file && (
        <>
          <SecretFilenameField
            value={write.filename}
            onChange={write.setFilename}
            error={write.filenameError}
            disabled={write.isPending}
            inputRef={filenameInput}
          />
          <div className="flex justify-end">
            <LoadingButton
              type="submit"
              loading={write.isPending}
              disabled={!write.isSendable}
            >
              {write.isPending ? "Uploading…" : "Upload file"}
            </LoadingButton>
          </div>
        </>
      )}
    </form>
  )
}

function StoredSecretFileFacts({
  credentialId,
  stored,
}: {
  credentialId: string
  stored: StoredSecretFile
}) {
  const [replaceOpen, setReplaceOpen] = useState(false)
  const [renameOpen, setRenameOpen] = useState(false)
  return (
    <div className="space-y-4">
      <div className="grid gap-3">
        <Fact label="File name">
          <span className="font-mono break-all">{stored.filename}</span>
        </Fact>
        {stored.size !== null && (
          <Fact label="Size">{secretFileSizeLabel(stored.size)}</Fact>
        )}
        {stored.sha256 && (
          <Fact label="SHA-256">
            <CopyValueButton
              value={stored.sha256}
              display={shortHash(stored.sha256)}
              noun="SHA-256"
            />
          </Fact>
        )}
        {stored.mimeType && <Fact label="Media type">{stored.mimeType}</Fact>}
      </div>
      <div className="flex gap-2 flex-wrap">
        <Button
          variant="outline"
          size="sm"
          onClick={() => setReplaceOpen(true)}
        >
          <Upload className="mr-2 h-4 w-4" />
          Replace file
        </Button>
        <Button variant="outline" size="sm" onClick={() => setRenameOpen(true)}>
          <Pencil className="mr-2 h-4 w-4" />
          Rename
        </Button>
      </div>
      <ReplaceSecretFileDialog
        open={replaceOpen}
        onOpenChange={setReplaceOpen}
        credentialId={credentialId}
        stored={stored}
      />
      <RenameSecretFileDialog
        open={renameOpen}
        onOpenChange={setRenameOpen}
        credentialId={credentialId}
        currentFilename={stored.filename}
      />
    </div>
  )
}
