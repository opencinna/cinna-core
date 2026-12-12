/** What the platform can see, stated wherever messages are read or written. */
export function MessagePrivacyNote() {
  return (
    <p className="text-xs text-muted-foreground">
      The platform can read messages; they are not end-to-end encrypted.
    </p>
  )
}

/** Where a draft's content is kept, on every surface that sends one (D15). */
export function DraftPrivacyNote({ className }: { className?: string }) {
  return (
    <p className={className ?? "text-xs text-muted-foreground"}>
      Messages are stored on your Cinna server and readable by it.
    </p>
  )
}
