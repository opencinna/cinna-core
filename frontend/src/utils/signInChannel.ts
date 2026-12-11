import { OpenAPI } from "@/client"

/**
 * How a sign-in page that has no `window.opener` (`useIsolatedOAuthPopup`)
 * reports back: our callback page announces how it ended on a
 * `BroadcastChannel`, which only pages of this origin can read or write, and
 * the tab that waits for that sign-in answers.
 *
 * The messages name the sign-in by a fingerprint of its OAuth `state`, never
 * by the state itself, and carry no code and no text: an authorization server
 * can send the popup to our callback page with any `error` it likes.
 */

const CHANNEL_NAME = "cinna-sign-in"
const HEARD_WITHIN_MS = 800

export type SignInResult = "succeeded" | "failed"

type Message =
  | { type: "ended"; id: string; result: SignInResult }
  | { type: "heard"; id: string }

/** 32 bits (FNV-1a) of a 256-bit random: tells sign-ins apart, no more. */
function fingerprint(state: string): string {
  let hash = 0x811c9dc5
  for (let i = 0; i < state.length; i++) {
    hash = Math.imul(hash ^ state.charCodeAt(i), 0x01000193)
  }
  return (hash >>> 0).toString(16)
}

function openChannel(): BroadcastChannel | null {
  return typeof BroadcastChannel === "undefined"
    ? null
    : new BroadcastChannel(CHANNEL_NAME)
}

/** Say how a sign-in ended; resolves to whether a tab was waiting for it. */
export function announceSignIn(
  state: string,
  result: SignInResult,
): Promise<boolean> {
  const channel = openChannel()
  if (!channel) return Promise.resolve(false)
  const id = fingerprint(state)
  return new Promise((resolve) => {
    const done = (heard: boolean) => {
      window.clearTimeout(timer)
      channel.close()
      resolve(heard)
    }
    const timer = window.setTimeout(() => done(false), HEARD_WITHIN_MS)
    channel.onmessage = ({ data }: MessageEvent<Message>) => {
      if (data?.type === "heard" && data.id === id) done(true)
    }
    channel.postMessage({ type: "ended", id, result } satisfies Message)
  })
}

/** Wait for one sign-in to end. Returns how to stop waiting. */
export function listenForSignIn(
  state: string,
  onEnded: (result: SignInResult) => void,
): () => void {
  const channel = openChannel()
  if (!channel) return () => {}
  const id = fingerprint(state)
  channel.onmessage = ({ data }: MessageEvent<Message>) => {
    if (data?.type !== "ended" || data.id !== id) return
    channel.postMessage({ type: "heard", id } satisfies Message)
    channel.close()
    onEnded(data.result === "succeeded" ? "succeeded" : "failed")
  }
  return () => channel.close()
}

function isLocalHttp(url: URL): boolean {
  return (
    url.protocol === "http:" &&
    /^(.+\.)?localhost$|^127\.0\.0\.1$/.test(url.hostname)
  )
}

/**
 * A page we may send the user to for a sign-in. Plain http is for developing
 * Cinna only: a local backend may be allowed to talk to local servers.
 */
export function isSignInUrl(value: string): boolean {
  try {
    const url = new URL(value)
    return (
      url.protocol === "https:" ||
      (url.protocol === "http:" &&
        isLocalHttp(new URL(OpenAPI.BASE || "/", window.location.origin)))
    )
  } catch {
    return false
  }
}
