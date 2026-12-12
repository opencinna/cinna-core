import { ApiError } from "@/client"

/** The user-facing sentence for a refused Open with agent (S10) or Make a task (S11). */
export function handOffErrorText(
  error: unknown,
  verb: "open" | "create",
): string {
  const status = error instanceof ApiError ? error.status : null
  const detail =
    error instanceof ApiError
      ? (error.body as { detail?: unknown } | undefined)?.detail
      : undefined
  switch (detail) {
    case "session_not_usable":
      return "That chat can't take this message. Pick another chat or start a new one."
    case "agent_not_found":
      return "That agent is no longer available. Pick another one."
    case "agent_not_ready":
      return "That agent has no running environment, so it can't open a new chat. Start it, or pick an existing chat."
    case "recipient_only":
      return "Only a message you received can be handed to an agent."
  }
  if (status === 413) {
    return "Your file storage is full, so the message's files can't be copied. Free up space and try again."
  }
  if (status === 404) return "This message is no longer available."
  return verb === "open"
    ? "Couldn't open the message. Try again."
    : "Couldn't create the task. Try again."
}
