import type { ReactNode } from "react"

import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"

export function FieldError({ id, message }: { id: string; message?: string }) {
  if (!message) return null
  return (
    <p id={id} className="text-xs text-destructive">
      {message}
    </p>
  )
}

/**
 * One labelled input with its error (or help) line underneath — the unit the
 * three OAuth application field groups are built from.
 */
export function OAuthAppTextField({
  id,
  label,
  value,
  onChange,
  placeholder,
  error,
  help,
  mono,
  required,
  maxLength,
  type = "text",
  autoComplete = "off",
}: {
  id: string
  label: string
  value: string
  onChange: (value: string) => void
  placeholder?: string
  error?: string
  /** Shown when there is no error. */
  help?: ReactNode
  mono?: boolean
  required?: boolean
  maxLength?: number
  type?: "text" | "password"
  autoComplete?: string
}) {
  const describedBy = error ? `${id}-error` : help ? `${id}-help` : undefined
  return (
    <div className="grid min-w-0 gap-1.5">
      <Label htmlFor={id}>
        {label}
        {required && <span className="text-destructive">*</span>}
      </Label>
      <Input
        id={id}
        type={type}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        aria-invalid={error ? true : undefined}
        aria-describedby={describedBy}
        maxLength={maxLength}
        className={mono ? "font-mono text-sm" : undefined}
        spellCheck={mono ? false : undefined}
        autoComplete={autoComplete}
      />
      {error ? (
        <FieldError id={`${id}-error`} message={error} />
      ) : (
        help && (
          <p id={`${id}-help`} className="text-xs text-muted-foreground">
            {help}
          </p>
        )
      )}
    </div>
  )
}
