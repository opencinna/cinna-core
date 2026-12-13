import { useMutation, useQuery } from "@tanstack/react-query"
import { Download } from "lucide-react"
import { useEffect } from "react"

import { ApiError, FilesService, type FileUploadPublic } from "@/client"
import { AttachmentPreviewBody } from "@/components/Chat/AttachmentPreviewBody"
import {
  downloadFile,
  formatFileSize,
} from "@/components/Chat/attachmentPreview"
import NotFound from "@/components/Common/NotFound"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import { RelativeTime } from "@/components/Common/RelativeTime"
import { LoadingButton } from "@/components/ui/loading-button"
import { Skeleton } from "@/components/ui/skeleton"
import useAuth from "@/hooks/useAuth"
import useCustomToast from "@/hooks/useCustomToast"
import { usePageHeader } from "@/routes/_layout"

/**
 * The API answers 404 for a missing file and for one the user may not open
 * (no existence oracle), and 422 for a malformed id: one state, never retried.
 */
function isFileUnavailable(error: unknown): boolean {
  return error instanceof ApiError && [404, 422].includes(error.status)
}

/** "PDF" from "report.pdf"; the MIME type when there is no extension. */
function typeLabel(file: FileUploadPublic): string {
  const dot = file.filename.lastIndexOf(".")
  const extension =
    dot > 0 && dot < file.filename.length - 1
      ? file.filename.slice(dot + 1).toUpperCase()
      : ""
  return extension || file.mime_type || ""
}

function FileLinkHeader({ file }: { file: FileUploadPublic }) {
  const { showErrorToast } = useCustomToast()
  const download = useMutation({
    mutationFn: () => downloadFile(file.id, file.filename),
    onError: () => showErrorToast(`Couldn't download ${file.filename}.`),
  })
  const facts = [typeLabel(file), formatFileSize(file.file_size)].filter(
    Boolean,
  )

  return (
    <>
      <div className="min-w-0">
        <h1 title={file.filename} className="truncate text-lg font-semibold">
          {file.filename}
        </h1>
        <p className="flex min-w-0 items-center gap-1 whitespace-nowrap text-xs text-muted-foreground">
          {facts.map((fact) => (
            <span key={fact} className="contents">
              <span className="truncate">{fact}</span>
              <span aria-hidden="true">·</span>
            </span>
          ))}
          <RelativeTime
            timestamp={file.uploaded_at}
            showTooltip
            className="shrink-0 whitespace-nowrap"
          />
        </p>
      </div>
      <LoadingButton
        size="sm"
        className="shrink-0"
        loading={download.isPending}
        onClick={() => download.mutate()}
      >
        {!download.isPending && <Download />}
        {download.isPending ? "Downloading…" : "Download"}
      </LoadingButton>
    </>
  )
}

/**
 * The page a Google Chat file button opens: what the file is, its preview,
 * and Download. Deliberately no link to the conversation it came from.
 */
export function FileLinkPage({ fileId }: { fileId: string }) {
  const { user } = useAuth()
  const { setHeaderContent } = usePageHeader()
  const query = useQuery({
    queryKey: ["files", fileId],
    queryFn: () => FilesService.getFile({ fileId }),
    retry: (count, error) => !isFileUnavailable(error) && count < 2,
  })
  const file = query.data
  const unavailable = isFileUnavailable(query.error)

  useEffect(() => {
    if (file) {
      setHeaderContent(<FileLinkHeader key={file.id} file={file} />)
    } else {
      setHeaderContent(query.isError ? null : <Skeleton className="h-5 w-48" />)
    }
    return () => setHeaderContent(null)
  }, [file, query.isError, setHeaderContent])

  if (unavailable) {
    const signedInAs = user?.email ? ` You're signed in as ${user.email}.` : ""
    return (
      <NotFound
        inline
        title="File not available"
        message={`This file doesn't exist, or the account you're signed in with can't open it.${signedInAs}`}
        fallbackPath="/"
      />
    )
  }

  return (
    <div className="min-h-0 flex-1 overflow-y-auto p-6 md:p-8">
      <div className="mx-auto w-full min-w-0 max-w-5xl">
        {file ? (
          <div className="overflow-hidden rounded-lg border">
            <AttachmentPreviewBody
              fileId={file.id}
              filename={file.filename}
              mimeType={file.mime_type}
            />
          </div>
        ) : query.isError ? (
          <QueryErrorAlert
            error={query.error}
            fallback="Couldn't load this file."
            onRetry={() => query.refetch()}
          />
        ) : (
          <Skeleton className="h-[70vh] w-full rounded-lg" />
        )}
      </div>
    </div>
  )
}
