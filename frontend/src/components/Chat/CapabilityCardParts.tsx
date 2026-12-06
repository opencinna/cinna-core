import type { ReactNode } from "react"

/** The chat card frame every capability card variant shares. */
export const CARD_CLASS =
  "w-full max-w-2xl space-y-2 rounded-lg border bg-card px-3 py-2.5 text-sm"

/** One state line: a 14px glyph and a sentence that wraps. */
export function StatusLine({
  icon,
  children,
}: {
  icon: ReactNode
  children: ReactNode
}) {
  return (
    <p className="flex min-w-0 items-start gap-2 text-xs">
      <span className="mt-px flex shrink-0">{icon}</span>
      <span className="min-w-0 break-words">{children}</span>
    </p>
  )
}
