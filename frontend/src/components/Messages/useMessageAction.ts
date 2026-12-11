import {
  useMutation,
  useMutationState,
  useQueryClient,
} from "@tanstack/react-query"

import {
  ApiError,
  type UserMessageParticipant,
  UserMessagesService,
} from "@/client"
import useCustomToast from "@/hooks/useCustomToast"
import { personName } from "./messageFormat"
import { invalidateUserMessages } from "./messageQueries"

export type MessageAction =
  | "archive"
  | "unarchive"
  | "handled"
  | "mute"
  | "unmute"
  | "delete"

/** The key every action on one message runs under, so its row shows pending. */
export function messageActionKey(messageId: string) {
  return ["user-message-action", messageId] as const
}

/** The action in flight on this message, if any. */
export function usePendingMessageAction(
  messageId: string,
): MessageAction | undefined {
  return useMutationState({
    filters: { mutationKey: messageActionKey(messageId), status: "pending" },
    select: (mutation) => mutation.state.variables as MessageAction,
  })[0]
}

function request(
  action: MessageAction,
  messageId: string,
  person: UserMessageParticipant | null,
): Promise<unknown> {
  switch (action) {
    case "archive":
    case "unarchive":
      return UserMessagesService.updateUserMessage({
        messageId,
        requestBody: { archived: action === "archive" },
      })
    case "handled":
      return UserMessagesService.updateUserMessage({
        messageId,
        requestBody: { handled: true },
      })
    case "mute":
      return UserMessagesService.muteUser({ userId: person?.id ?? "" })
    case "unmute":
      return UserMessagesService.unmuteUser({ userId: person?.id ?? "" })
    case "delete":
      return UserMessagesService.deleteUserMessage({ messageId })
  }
}

function copy(action: MessageAction, name: string) {
  switch (action) {
    case "archive":
      return { done: "Message archived", verb: "archive the message" }
    case "unarchive":
      return { done: "Message unarchived", verb: "unarchive the message" }
    case "handled":
      return { done: "Marked as done", verb: "mark the message as done" }
    case "mute":
      return { done: `${name} muted`, verb: `mute ${name}` }
    case "unmute":
      return { done: `${name} unmuted`, verb: `unmute ${name}` }
    case "delete":
      return { done: "Message deleted", verb: "delete the message" }
  }
}

/** Archive, done, mute and delete, shared by the list and the message page. */
export function useMessageAction(
  messageId: string,
  person: UserMessageParticipant | null,
  {
    onSuccess,
    onGone,
  }: {
    onSuccess?: (action: MessageAction) => void
    /** The message had already gone; the lists are refreshed quietly. */
    onGone?: () => void
  } = {},
) {
  const queryClient = useQueryClient()
  const { showSuccessToast, showErrorToast } = useCustomToast()

  return useMutation({
    mutationKey: messageActionKey(messageId),
    mutationFn: (action: MessageAction) => request(action, messageId, person),
    onSuccess: (_, action) => {
      showSuccessToast(copy(action, personName(person)).done)
      onSuccess?.(action)
    },
    onError: (error, action) => {
      const onPerson = action === "mute" || action === "unmute"
      if (!onPerson && error instanceof ApiError && error.status === 404) {
        onGone?.()
        return
      }
      showErrorToast(
        `Couldn't ${copy(action, personName(person)).verb}. Try again.`,
      )
    },
    // Returned, so the row stays pending until the list has refetched.
    onSettled: () => invalidateUserMessages(queryClient),
  })
}
