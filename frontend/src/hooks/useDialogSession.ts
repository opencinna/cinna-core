import { useCallback, useState } from "react"

/**
 * Mount-per-open state for a dialog: `key` changes on every open, so a dialog
 * rendered with `key={session.key}` starts each open with a fresh form.
 */
export function useDialogSession() {
  const [open, setOpen] = useState(false)
  const [key, setKey] = useState(0)
  const show = useCallback(() => {
    setKey((k) => k + 1)
    setOpen(true)
  }, [])
  return { open, key, show, setOpen }
}
