import type { FileUploadPublic } from "@/client"

/**
 * The search of a plain link to a chat: nothing to send on arrival. The
 * session route's `initialMessage` sends itself, so a link that only opens a
 * chat names every field as absent.
 */
export const PLAIN_SESSION_SEARCH = {
  initialMessage: undefined,
  fileIds: undefined,
  fileObjects: undefined,
  pageContext: undefined,
} as const

/** Text and files to put in a chat's composer, unsent. */
export interface ComposerHandoff {
  text: string
  files: FileUploadPublic[]
}

const handoffs = new Map<string, ComposerHandoff>()

/**
 * Leaves a composer prefill for the chat the user is about to open (Open
 * with agent). Unlike `initialMessage`, nothing is sent: the session page
 * takes it once and puts it in its composer.
 */
export function leaveComposerHandoff(
  sessionId: string,
  handoff: ComposerHandoff,
): void {
  handoffs.set(sessionId, handoff)
}

/** The prefill left for this chat, once; `undefined` when there is none. */
export function takeComposerHandoff(
  sessionId: string,
): ComposerHandoff | undefined {
  const handoff = handoffs.get(sessionId)
  handoffs.delete(sessionId)
  return handoff
}
