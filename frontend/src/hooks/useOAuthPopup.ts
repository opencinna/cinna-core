import { useCallback, useRef, useState } from "react"

const POPUP_WIDTH = 600
const POPUP_HEIGHT = 700
const POPUP_POLL_MS = 500

/**
 * Open an authorization URL in a centred popup and report when it closes.
 *
 * The provider's callback page closes the popup itself, so "closed" is the one
 * signal every sign-in flow shares; the caller refetches whatever the grant
 * changes. Extracted from `FinishSetupSlotRow` when the capability card's MCP
 * sign-in became its second consumer.
 *
 * `open` returns `false` when the browser blocked the popup. The poll
 * deliberately outlives an unmount: a dialog closed while the popup is open
 * must still refetch once the grant lands.
 */
export function useOAuthPopup({ onClosed }: { onClosed: () => void }) {
  const [waiting, setWaiting] = useState(false)
  const timerRef = useRef<number | null>(null)
  const onClosedRef = useRef(onClosed)
  onClosedRef.current = onClosed

  const open = useCallback((url: string): boolean => {
    const left = window.screenX + (window.outerWidth - POPUP_WIDTH) / 2
    const top = window.screenY + (window.outerHeight - POPUP_HEIGHT) / 2
    const popup = window.open(
      url,
      "oauth-authorization",
      `width=${POPUP_WIDTH},height=${POPUP_HEIGHT},left=${left},top=${top}`,
    )
    if (!popup) return false
    setWaiting(true)
    if (timerRef.current !== null) window.clearInterval(timerRef.current)
    timerRef.current = window.setInterval(() => {
      if (popup.closed) {
        if (timerRef.current !== null) window.clearInterval(timerRef.current)
        timerRef.current = null
        setWaiting(false)
        onClosedRef.current()
      }
    }, POPUP_POLL_MS)
    return true
  }, [])

  return { open, waiting }
}
