import { Download } from "lucide-react"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { AttachmentPreviewBody } from "./AttachmentPreviewBody"
import { downloadFile, formatFileSize } from "./attachmentPreview"

interface AttachmentPreviewModalProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  fileId: string
  filename: string
  mimeType: string
  size?: number
}

export function AttachmentPreviewModal({
  open,
  onOpenChange,
  fileId,
  filename,
  mimeType,
  size,
}: AttachmentPreviewModalProps) {
  const handleDownload = async () => {
    try {
      await downloadFile(fileId, filename)
    } catch (e) {
      console.error("Failed to download attachment:", e)
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-4xl p-0 gap-0">
        <DialogHeader className="px-6 py-4 border-b">
          <div className="flex items-center justify-between gap-4 pr-6">
            <div className="min-w-0">
              <DialogTitle className="truncate text-base">
                {filename}
              </DialogTitle>
              {size != null && (
                <p className="text-xs text-muted-foreground">
                  {formatFileSize(size)}
                </p>
              )}
            </div>
            <Button
              variant="outline"
              size="sm"
              onClick={handleDownload}
              className="shrink-0"
            >
              <Download className="h-4 w-4 mr-2" />
              Download
            </Button>
          </div>
        </DialogHeader>
        {/* Mounted only while open (Radix unmounts closed content), so the
            preview is fetched on open and its object URL revoked on close. */}
        <div className="overflow-hidden">
          <AttachmentPreviewBody
            fileId={fileId}
            filename={filename}
            mimeType={mimeType}
            onDownload={handleDownload}
          />
        </div>
      </DialogContent>
    </Dialog>
  )
}
