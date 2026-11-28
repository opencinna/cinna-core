import { File as FileIcon, X } from "lucide-react"
import {
  type ChangeEvent,
  type RefObject,
  useEffect,
  useRef,
  useState,
} from "react"
import { useDropzone } from "react-dropzone"

import { Button } from "@/components/ui/button"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { cn } from "@/lib/utils"
import { formatBytes } from "@/utils/format"

interface SecretFilePickerProps {
  file: File | null
  onChange: (file: File | null) => void
  /** A problem with the picked file, shown under its summary line. */
  error?: string | null
  disabled?: boolean
  /** Where focus goes after a pick (the File name field): the drop zone that
   * held the activated control unmounts. Clear returns focus to "Choose file". */
  focusAfterPick?: RefObject<HTMLInputElement | null>
}

/**
 * Pick one file for a Secret file credential: a dashed drop zone with
 * "Choose file", replaced after a pick by one summary line (name · size) with
 * a Clear button. The single-file sibling of `Common/UploadSourcePicker`,
 * whose drop-zone and summary-line classes it copies. Only the `File` handle
 * is kept; its bytes are read by the write that sends them.
 */
export function SecretFilePicker({
  file,
  onChange,
  error,
  disabled,
  focusAfterPick,
}: SecretFilePickerProps) {
  const input = useRef<HTMLInputElement>(null)
  const chooseButton = useRef<HTMLButtonElement>(null)
  const [dropError, setDropError] = useState<string | null>(null)
  const [focusTarget, setFocusTarget] = useState<"picked" | "cleared" | null>(
    null,
  )
  useEffect(() => {
    if (!focusTarget) return
    if (focusTarget === "picked" && file) focusAfterPick?.current?.focus()
    if (focusTarget === "cleared" && !file) chooseButton.current?.focus()
    setFocusTarget(null)
  }, [focusTarget, file, focusAfterPick])
  const choose = (picked: File) => {
    setDropError(null)
    onChange(picked)
    setFocusTarget("picked")
  }
  const { getRootProps, getInputProps, isDragActive } = useDropzone({
    multiple: false,
    noClick: true,
    noKeyboard: true,
    disabled,
    onDrop: (accepted, rejected) => {
      if (accepted.length === 1 && rejected.length === 0) choose(accepted[0])
      else setDropError("Choose one file.")
    },
  })

  const fromInput = (e: ChangeEvent<HTMLInputElement>) => {
    const picked = e.target.files?.[0]
    if (picked) choose(picked)
    e.target.value = ""
  }

  if (file) {
    return (
      <div className="space-y-1.5">
        <div className="flex items-center gap-2 rounded-md border px-3 py-2">
          <FileIcon className="h-4 w-4 shrink-0 text-muted-foreground" />
          <span className="min-w-0 flex-1 truncate text-sm">
            {file.name} · {formatBytes(file.size)}
          </span>
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="h-7 w-7"
                aria-label="Clear"
                disabled={disabled}
                onClick={() => {
                  onChange(null)
                  setFocusTarget("cleared")
                }}
              >
                <X className="h-3.5 w-3.5" />
              </Button>
            </TooltipTrigger>
            <TooltipContent side="top" className="text-xs">
              Clear
            </TooltipContent>
          </Tooltip>
        </div>
        {error && (
          <p className="text-sm text-destructive break-words" role="alert">
            {error}
          </p>
        )}
      </div>
    )
  }

  return (
    <div
      {...getRootProps()}
      className={cn(
        "rounded-md border border-dashed p-4 text-center text-sm",
        isDragActive && "border-primary bg-primary/5",
      )}
    >
      <input {...getInputProps()} />
      <p className="text-muted-foreground">Drop a file here</p>
      <Button
        ref={chooseButton}
        type="button"
        variant="link"
        size="sm"
        className="mt-1"
        disabled={disabled}
        onClick={() => input.current?.click()}
      >
        Choose file
      </Button>
      <p className="text-xs text-muted-foreground">Up to 1 MB</p>
      {dropError && (
        <p className="text-sm text-destructive break-words" role="alert">
          {dropError}
        </p>
      )}
      <input
        ref={input}
        type="file"
        className="hidden"
        onChange={fromInput}
        data-testid="secret-file-input"
      />
    </div>
  )
}
