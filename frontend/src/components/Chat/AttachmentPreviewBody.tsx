import { Download, FileWarning, Loader2 } from "lucide-react"
import { useEffect, useState } from "react"

import { CSVViewer } from "@/components/Environment/CSVViewer"
import { JSONViewer } from "@/components/Environment/JSONViewer"
import { MarkdownViewer } from "@/components/Environment/MarkdownViewer"
import { TextViewer } from "@/components/Environment/TextViewer"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import { classifyMime, fetchFileBlob } from "./attachmentPreview"

interface AttachmentPreviewBodyProps {
  fileId: string
  filename: string
  mimeType: string
  /**
   * The modal passes its download: the "no preview" and "preview failed"
   * states then offer it, and loading is a spinner. The file page passes
   * nothing (its header owns the one Download): loading is a skeleton filling
   * the pane and a failed preview offers Retry.
   */
  onDownload?: () => void
}

type Preview =
  | { status: "loading" }
  | { status: "error" }
  | { status: "url"; url: string }
  | { status: "text"; text: string }

/**
 * The inline preview of one uploaded file: fetched once on mount through
 * `/files/{id}/download?disposition=inline`, rendered by kind. Object URLs are
 * revoked on unmount and on every re-fetch.
 */
export function AttachmentPreviewBody({
  fileId,
  filename,
  mimeType,
  onDownload,
}: AttachmentPreviewBodyProps) {
  const classified = classifyMime(mimeType)
  // Browsers without a built-in PDF viewer (headless, Android, in-app webviews)
  // render a PDF iframe as a blank pane: treat the file as non-previewable.
  const kind =
    classified === "pdf" && navigator.pdfViewerEnabled === false
      ? "none"
      : classified
  const [preview, setPreview] = useState<Preview>({ status: "loading" })
  const [attempt, setAttempt] = useState(0)

  // biome-ignore lint/correctness/useExhaustiveDependencies: `attempt` re-runs the fetch on Retry
  useEffect(() => {
    if (kind === "none") return
    let cancelled = false
    let url: string | null = null
    setPreview({ status: "loading" })

    fetchFileBlob(fileId, { inline: true })
      .then(async (blob) => {
        if (cancelled) return
        if (kind === "image" || kind === "pdf") {
          url = window.URL.createObjectURL(blob)
          setPreview({ status: "url", url })
        } else {
          const text = await blob.text()
          if (!cancelled) setPreview({ status: "text", text })
        }
      })
      .catch((e) => {
        if (cancelled) return
        console.error("Failed to load attachment preview:", e)
        setPreview({ status: "error" })
      })

    return () => {
      cancelled = true
      if (url) window.URL.revokeObjectURL(url)
    }
  }, [fileId, kind, attempt])

  if (kind === "none") {
    return (
      <div className="flex flex-col items-center justify-center gap-4 px-6 py-12 text-center">
        <FileWarning className="h-8 w-8 text-muted-foreground" />
        <p className="text-sm text-muted-foreground">
          {onDownload
            ? "No preview available for this file type."
            : "No preview for this file type. Use Download to open it."}
        </p>
        {onDownload && <DownloadFallback onDownload={onDownload} />}
      </div>
    )
  }

  if (preview.status === "loading") {
    return onDownload ? (
      <div className="flex items-center justify-center gap-2 py-16 text-muted-foreground">
        <Loader2 className="h-5 w-5 animate-spin" />
        <span className="text-sm">Loading preview…</span>
      </div>
    ) : (
      <Skeleton className="h-[70vh] w-full rounded-none" />
    )
  }

  if (preview.status === "error") {
    return (
      <div className="flex flex-col items-center justify-center gap-4 px-6 py-12 text-center">
        <FileWarning className="h-8 w-8 text-destructive" />
        <p className="text-sm text-destructive">
          {onDownload
            ? "Couldn't load preview — try downloading."
            : "Couldn't load the preview."}
        </p>
        {onDownload ? (
          <DownloadFallback onDownload={onDownload} />
        ) : (
          <Button
            variant="outline"
            size="sm"
            onClick={() => setAttempt((n) => n + 1)}
          >
            Retry
          </Button>
        )}
      </div>
    )
  }

  if (preview.status === "url") {
    return kind === "image" ? (
      <div className="flex max-h-[70vh] items-center justify-center overflow-auto p-4">
        <img
          src={preview.url}
          alt={filename}
          className="max-h-[68vh] max-w-full object-contain"
        />
      </div>
    ) : (
      <iframe
        src={preview.url}
        title={filename}
        className="h-[70vh] w-full border-0"
      />
    )
  }

  return (
    <div className="h-[70vh] overflow-hidden">
      {kind === "csv" && <CSVViewer content={preview.text} />}
      {kind === "markdown" && <MarkdownViewer content={preview.text} />}
      {kind === "json" && <JSONViewer content={preview.text} />}
      {kind === "text" && <TextViewer content={preview.text} />}
    </div>
  )
}

function DownloadFallback({ onDownload }: { onDownload: () => void }) {
  return (
    <Button variant="outline" onClick={onDownload}>
      <Download className="mr-2 h-4 w-4" />
      Download
    </Button>
  )
}
