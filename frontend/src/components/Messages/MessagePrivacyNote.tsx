/** What the platform can see, stated wherever messages are read or written. */
export function MessagePrivacyNote() {
  return (
    <p className="text-xs text-muted-foreground">
      The platform can read messages; they are not end-to-end encrypted.
    </p>
  )
}
