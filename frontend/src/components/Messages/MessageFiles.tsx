import { useMutation } from "@tanstack/react-query"
import { Download, Loader2 } from "lucide-react"
import { useRef, useState } from "react"

import type { UserMessageFilePublic } from "@/client"
import { ListRow, ListRowGroup } from "@/components/Common/ListRow"
import { Button } from "@/components/ui/button"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import useCustomToast from "@/hooks/useCustomToast"
import { downloadAuthenticatedFile } from "@/utils"
import { formatBytes } from "@/utils/format"

const PREVIEW = 5

/** Fetches one file to the user's disk. */
export type DownloadFile = (file: UserMessageFilePublic) => Promise<unknown>

/**
 * A download from a files route (`…/{id}/files/{file_id}`). Not the generated
 * client, which reads a binary file as text.
 */
export function filesRouteDownload(base: string): DownloadFile {
  return (file) =>
    downloadAuthenticatedFile(
      `${base}/files/${file.id}`,
      file.name.split("/").pop() || file.name,
    )
}

/** A sent or received message's files. */
export function messageFileDownload(messageId: string): DownloadFile {
  return filesRouteDownload(`/api/v1/messages/${messageId}`)
}

function FileRow({
  file,
  download: fetchFile,
}: {
  file: UserMessageFilePublic
  download: DownloadFile
}) {
  const { showErrorToast } = useCustomToast()
  const download = useMutation({
    mutationFn: () => fetchFile(file),
    onError: () => showErrorToast(`Couldn't download ${file.name}.`),
  })

  return (
    <ListRow
      title={
        <Tooltip>
          <TooltipTrigger asChild>
            <span>{file.name}</span>
          </TooltipTrigger>
          <TooltipContent side="top" className="max-w-sm break-words text-xs">
            {file.name}
          </TooltipContent>
        </Tooltip>
      }
      flags={
        <span className="text-xs text-muted-foreground">
          {formatBytes(file.size)}
        </span>
      }
    >
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            variant="ghost"
            size="icon"
            className="h-7 w-7"
            // Not `disabled`, which would also take the tooltip away.
            aria-disabled={download.isPending}
            aria-label={`Download ${file.name}`}
            onClick={() => {
              if (!download.isPending) download.mutate()
            }}
          >
            {download.isPending ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <Download className="h-3.5 w-3.5" />
            )}
          </Button>
        </TooltipTrigger>
        <TooltipContent side="top" className="text-xs">
          {download.isPending ? "Downloading…" : "Download"}
        </TooltipContent>
      </Tooltip>
    </ListRow>
  )
}

export function MessageFiles({
  files,
  download,
}: {
  files: UserMessageFilePublic[]
  download: DownloadFile
}) {
  const [showAll, setShowAll] = useState(false)
  const ref = useRef<HTMLElement>(null)
  if (files.length === 0) return null
  const shown = showAll ? files : files.slice(0, PREVIEW)

  return (
    <section ref={ref} tabIndex={-1} className="space-y-2 outline-none">
      <h2 className="text-sm font-medium">Files ({files.length})</h2>
      <ListRowGroup>
        {shown.map((file) => (
          <FileRow key={file.id} file={file} download={download} />
        ))}
      </ListRowGroup>
      {shown.length < files.length && (
        <Button
          variant="link"
          size="sm"
          className="h-auto p-0"
          onClick={() => {
            setShowAll(true)
            // The button goes, so focus moves to the list it opened.
            ref.current?.focus()
          }}
        >
          Show all ({files.length})
        </Button>
      )}
    </section>
  )
}
