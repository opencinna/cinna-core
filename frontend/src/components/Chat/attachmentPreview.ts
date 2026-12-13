import { fetchAuthenticatedBlob, saveBlobAs } from "@/utils"

/**
 * Helpers shared by every surface that previews or downloads an uploaded file
 * (the chat's `AttachmentPreviewModal` and the `/files/$fileId` page).
 *
 * `classifyMime` is the one MIME allowlist for inline previews; keep it here so
 * the modal and the page cannot drift apart.
 */

export type PreviewKind =
  | "image"
  | "pdf"
  | "csv"
  | "markdown"
  | "json"
  | "text"
  | "none"

export function classifyMime(mimeType: string): PreviewKind {
  const mime = (mimeType || "").toLowerCase()
  if (mime.startsWith("image/")) return "image"
  if (mime === "application/pdf") return "pdf"
  if (mime === "text/csv") return "csv"
  if (mime === "text/markdown" || mime === "text/x-markdown") return "markdown"
  if (mime === "application/json") return "json"
  if (mime.startsWith("text/")) return "text"
  return "none"
}

export function formatFileSize(bytes?: number): string {
  if (bytes == null) return ""
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

/** Authenticated blob fetch against the files download endpoint. */
export async function fetchFileBlob(
  fileId: string,
  { inline }: { inline: boolean },
): Promise<Blob> {
  const dispositionParam = inline ? "?disposition=inline" : ""
  return fetchAuthenticatedBlob(
    `/api/v1/files/${fileId}/download${dispositionParam}`,
  )
}

export async function downloadFile(
  fileId: string,
  filename: string,
): Promise<void> {
  saveBlobAs(await fetchFileBlob(fileId, { inline: false }), filename)
}
