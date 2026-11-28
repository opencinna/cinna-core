import { type Ref, useId } from "react"

import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"

import { SECRET_FILENAME_HELP } from "./secretFileErrors"

interface SecretFilenameFieldProps {
  value: string
  onChange: (value: string) => void
  /** The rule the value breaks, client-side or from the server. */
  error?: string | null
  disabled?: boolean
  inputRef?: Ref<HTMLInputElement>
}

/**
 * The "File name" field of the Secret file upload, replace and rename forms:
 * the name agents find the file by. Styled like a `FormItem` (label, input,
 * description, message) without a react-hook-form context, because each of
 * those forms holds one value next to a picked `File`.
 */
export function SecretFilenameField({
  value,
  onChange,
  error,
  disabled,
  inputRef,
}: SecretFilenameFieldProps) {
  const id = useId()
  return (
    <div className="grid gap-2">
      <Label htmlFor={id} className={error ? "text-destructive" : undefined}>
        File name
      </Label>
      <Input
        ref={inputRef}
        id={id}
        className="font-mono"
        value={value}
        maxLength={128}
        autoComplete="off"
        spellCheck={false}
        disabled={disabled}
        aria-invalid={!!error}
        aria-describedby={`${id}-help${error ? ` ${id}-error` : ""}`}
        onChange={(e) => onChange(e.target.value)}
      />
      <p id={`${id}-help`} className="text-muted-foreground text-sm">
        {SECRET_FILENAME_HELP}
      </p>
      {error && (
        <p id={`${id}-error`} className="text-destructive text-sm">
          {error}
        </p>
      )}
    </div>
  )
}
