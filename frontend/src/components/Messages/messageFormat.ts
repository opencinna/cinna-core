import type {
  UserMessageListItem,
  UserMessageParticipant,
  UserMessagePublic,
} from "@/client"

export const TITLE_MAX = 200
export const SUMMARY_MAX = 500
/** The server's limit on a body, in UTF-8 bytes. */
export const BODY_MAX_BYTES = 200 * 1024

type Parties = Pick<UserMessageListItem, "sender" | "recipient">

/** Anything the user did not send is received, including from a deleted user. */
export function isSentBy(message: Parties, userId: string): boolean {
  return message.sender?.id === userId
}

/** The other person; `null` once their account is deleted. */
export function otherPerson(
  message: Parties,
  userId: string,
): UserMessageParticipant | null {
  const person = isSentBy(message, userId) ? message.recipient : message.sender
  return person ?? null
}

export function personName(person: UserMessageParticipant | null): string {
  return person?.name || "Deleted user"
}

/** Received and not opened yet. Never asked of a sent message (I1). */
export function isUnread(
  message: Parties & Pick<UserMessageListItem, "read_at">,
  userId: string,
): boolean {
  return !isSentBy(message, userId) && !message.read_at
}

/** A long web reply's summary is the start of its body; don't show it twice. */
export function summaryRepeatsBody(
  message: Pick<UserMessagePublic, "summary" | "body">,
): boolean {
  return (
    message.summary.endsWith("…") &&
    message.body.startsWith(message.summary.slice(0, -1))
  )
}

// The server counts code points, so these do too.
function clip(text: string, max: number): string {
  return [...text].slice(0, max).join("")
}

/** A reply typed on the web, as the API's title, summary and body. */
export function replyContent(originalTitle: string, text: string) {
  const reply = text.trim()
  const short = [...reply].length <= SUMMARY_MAX
  return {
    title: clip(
      /^re:/i.test(originalTitle) ? originalTitle : `Re: ${originalTitle}`,
      TITLE_MAX,
    ),
    summary: short ? reply : `${clip(reply, SUMMARY_MAX - 1)}…`,
    body: short ? "" : reply,
  }
}
