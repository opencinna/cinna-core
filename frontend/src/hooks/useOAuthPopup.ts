import { useCallback, useRef, useState } from "react"

import {
  isSignInUrl,
  listenForSignIn,
  type SignInResult,
} from "@/utils/signInChannel"

const POPUP_WIDTH = 600
const POPUP_HEIGHT = 700
const POPUP_POLL_MS = 500
/** The longest the spinner waits on the refetch after a sign-in ends. */
const END_REFETCH_CAP_MS = 10_000
/** How long the server keeps a started sign-in; nothing comes of it after. */
const SIGN_IN_LIFETIME_MS = 10 * 60 * 1000

function popupFeatures(): string {
  const left = window.screenX + (window.outerWidth - POPUP_WIDTH) / 2
  const top = window.screenY + (window.outerHeight - POPUP_HEIGHT) / 2
  return `width=${POPUP_WIDTH},height=${POPUP_HEIGHT},left=${left},top=${top}`
}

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
    const popup = window.open(url, "oauth-authorization", popupFeatures())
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

/**
 * Open a page we don't trust, without giving it a `window.opener` with which
 * it could send the Cinna tab elsewhere. Null when the browser blocked it.
 *
 * The `noopener` feature would make `window.open` return null either way. So
 * the window opens on `about:blank`, which is still ours, and lets go of its
 * opener there; the browser keeps it that way through every later navigation.
 * Always a new window: opening a *named* one that a sign-in page already sits
 * in would make us that page's opener again.
 */
function openWithoutOpener(url: string): Window | null {
  if (!isSignInUrl(url)) return null
  const popup = window.open("about:blank", "_blank", popupFeatures())
  if (!popup) return null
  popup.opener = null
  popup.location.replace(url)
  return popup
}

function stateOf(url: string): string {
  return new URL(url).searchParams.get("state") || ""
}

export type SignInEnd = SignInResult | "closed"

/**
 * `useOAuthPopup` for a sign-in page a third party chose (a plugin's MCP
 * server): the page gets no opener, and our callback page reports through
 * `signInChannel` instead.
 *
 * `waiting` ends when the callback page reports, when the popup closes, or
 * when the sign-in is too old to succeed; `onEnded` runs first and may be
 * called again, as a page with a `Cross-Origin-Opener-Policy` looks closed
 * to us while the user is still on it. Like above, all of it outlives an
 * unmount.
 */
export function useIsolatedOAuthPopup({
  onEnded,
}: {
  onEnded: (end: SignInEnd) => Promise<void>
}) {
  const [waiting, setWaiting] = useState(false)
  const latestRef = useRef(0)
  const onEndedRef = useRef(onEnded)
  onEndedRef.current = onEnded

  const open = useCallback((url: string): boolean => {
    const popup = openWithoutOpener(url)
    if (!popup) return false
    latestRef.current += 1
    const run = latestRef.current
    setWaiting(true)

    const end = async (how: SignInEnd) => {
      try {
        await Promise.race([
          onEndedRef.current(how),
          new Promise<void>((resolve) =>
            window.setTimeout(resolve, END_REFETCH_CAP_MS),
          ),
        ])
      } finally {
        if (latestRef.current === run) setWaiting(false)
      }
    }
    let polling = true
    const stopPolling = () => {
      polling = false
      window.clearInterval(poll)
    }
    const poll = window.setInterval(() => {
      if (!popup.closed) return
      stopPolling()
      void end("closed")
    }, POPUP_POLL_MS)
    const stopListening = listenForSignIn(stateOf(url), (result) => {
      stopPolling()
      window.clearTimeout(deadline)
      void end(result)
    })
    const deadline = window.setTimeout(() => {
      stopListening()
      if (!polling) return
      stopPolling()
      void end("closed")
    }, SIGN_IN_LIFETIME_MS)
    return true
  }, [])

  return { open, waiting }
}
