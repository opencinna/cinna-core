import {
  useMutation,
  useMutationState,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query"
import { useRef } from "react"

import {
  ApiError,
  type UserMessageDraftListItem,
  type UserMessageDraftPublic,
  type UserMessageDraftUpdate,
  type UserMessagePublic,
  UserMessagesService,
} from "@/client"
import { parseTimestamp } from "@/components/Common/RelativeTime"
import { invalidateUserMessages } from "./messageQueries"

export const DRAFTS_PAGE_SIZE = 30

/** Under the messages root, so `invalidateUserMessages` and its events cover them. */
export const draftKeys = {
  all: ["user-messages", "drafts"] as const,
  box: (page: number) => ["user-messages", "drafts", "box", page] as const,
  message: (sessionId: string, agentMessageId: string) =>
    ["user-messages", "drafts", "message", sessionId, agentMessageId] as const,
  detail: (id: string) => ["user-messages", "drafts", "detail", id] as const,
}

export type DraftStatus = "pending" | "sent" | "declined" | "expired"

/** A draft whose recipient is not settled yet: the user must pick one. */
export function needsRecipient(
  draft: Pick<UserMessageDraftListItem, "recipient_state" | "recipient">,
): boolean {
  return draft.recipient_state !== "resolved" || !draft.recipient
}

/** `true` when ≤ 24 h are left before the draft expires. */
export function expiresSoon(expiresAt: string, now = Date.now()): boolean {
  const at = parseTimestamp(expiresAt)
  return at !== null && at.getTime() - now <= 24 * 60 * 60 * 1000
}

/** The drafts one agent message made, for its `messages_send` cards. */
export function useMessageDrafts(
  sessionId: string | undefined,
  agentMessageId: string | undefined,
) {
  return useQuery({
    queryKey: draftKeys.message(sessionId ?? "", agentMessageId ?? ""),
    queryFn: () =>
      UserMessagesService.listUserMessageDrafts({
        sessionId: sessionId ?? "",
        agentMessageId: agentMessageId ?? "",
        status: "all",
        limit: 100,
      }),
    enabled: !!sessionId && !!agentMessageId,
  })
}

export function isDraftGone(error: unknown): boolean {
  return error instanceof ApiError && [404, 422].includes(error.status)
}

/** One draft with its body and candidates. */
export function useDraft(draftId: string | undefined, enabled = true) {
  return useQuery({
    queryKey: draftKeys.detail(draftId ?? ""),
    queryFn: () =>
      UserMessagesService.getUserMessageDraft({ draftId: draftId ?? "" }),
    enabled: enabled && !!draftId,
    retry: (count, error) => !isDraftGone(error) && count < 2,
  })
}

/** What happens to the surface after a refusal (UI spec › Error texts). */
export type DraftErrorNext =
  | "refetch"
  | "gone"
  | "pickRecipient"
  | "focusTo"
  | "none"

export interface DraftErrorCopy {
  text: string
  next: DraftErrorNext
}

export type DraftActionKind = "send" | "decline" | "save"

const VERB: Record<DraftActionKind, string> = {
  send: "send",
  decline: "decline",
  save: "save",
}

function errorCode(error: unknown): string | undefined {
  if (!(error instanceof ApiError)) return undefined
  const detail = (error.body as { detail?: unknown } | undefined)?.detail
  return typeof detail === "string" ? detail : undefined
}

/** The user-facing sentence for a refused draft call. */
export function draftErrorCopy(
  error: unknown,
  kind: DraftActionKind,
  recipientName?: string,
): DraftErrorCopy {
  const status = error instanceof ApiError ? error.status : null
  const code = errorCode(error)
  switch (code) {
    case "draft_expired":
      return {
        text: "This message expired before it was sent. Nothing was sent.",
        next: "refetch",
      }
    case "draft_not_pending":
      return {
        text: "This message was already sent or declined.",
        next: "refetch",
      }
    case "draft_changed":
      return {
        text: "This message was changed somewhere else. Check it, then try again.",
        next: "refetch",
      }
    case "client_ref_conflict":
    case "client_ref_used":
      return {
        text: "This message was already sent. Check Sent.",
        next: "refetch",
      }
    case "recipient_required":
      return { text: "Choose who receives this message.", next: "focusTo" }
    case "recipient_unavailable":
      return {
        text: `${recipientName || "That person"}'s account is no longer active. Choose another person.`,
        next: "pickRecipient",
      }
    case "recipient_self":
      return { text: "You can't send a message to yourself.", next: "none" }
    case "reply_recipient_mismatch":
      return {
        text: "This is a reply, so it can only go to the person who wrote that message.",
        next: "none",
      }
  }
  if (status === 429) {
    return {
      text: "You've sent too many messages. Try again later.",
      next: "none",
    }
  }
  if (status === 404) {
    return { text: "This message is no longer available.", next: "gone" }
  }
  return {
    text: `Couldn't ${VERB[kind]} the message. Try again.`,
    next: "none",
  }
}

/** Edits carried by a save or a send; absent fields are left as they are. */
export type DraftEdits = Omit<UserMessageDraftUpdate, "remove_file_ids"> & {
  remove_file_ids?: string[]
}

export type DraftActionVariables =
  | { kind: "send"; edits?: DraftEdits }
  | { kind: "decline" }
  | { kind: "save"; edits: DraftEdits }

export interface DraftActionResult {
  draft: UserMessageDraftPublic
  /** Set by a send. */
  message?: UserMessagePublic
}

export function draftActionKey(draftId: string) {
  return ["user-message-draft-action", draftId] as const
}

/** The action in flight on this draft, if any (rows show it in the menu slot). */
export function usePendingDraftAction(
  draftId: string,
): DraftActionKind | undefined {
  return useMutationState({
    filters: { mutationKey: draftActionKey(draftId), status: "pending" },
    select: (mutation) =>
      (mutation.state.variables as DraftActionVariables).kind,
  })[0]
}

export const DRAFT_PENDING_LABEL: Record<DraftActionKind, string> = {
  send: "Sending…",
  decline: "Declining…",
  save: "Saving…",
}

/**
 * Send, decline and save of one draft, shared by the chat card, the box and
 * its dialog. One `client_ref` per mounted surface, so a retried send after a
 * lost answer replays instead of sending twice.
 */
export function useDraftAction(draftId: string) {
  const queryClient = useQueryClient()
  const clientRef = useRef(crypto.randomUUID())

  return useMutation({
    mutationKey: draftActionKey(draftId),
    mutationFn: async (
      variables: DraftActionVariables,
    ): Promise<DraftActionResult> => {
      switch (variables.kind) {
        case "send": {
          const sent = await UserMessagesService.sendUserMessageDraft({
            draftId,
            requestBody: { ...variables.edits, client_ref: clientRef.current },
          })
          return { draft: sent.draft, message: sent.message }
        }
        case "decline":
          return {
            draft: await UserMessagesService.declineUserMessageDraft({
              draftId,
            }),
          }
        case "save":
          return {
            draft: await UserMessagesService.updateUserMessageDraft({
              draftId,
              requestBody: variables.edits,
            }),
          }
      }
    },
    onSuccess: ({ draft }) => {
      queryClient.setQueryData(draftKeys.detail(draft.id), draft)
    },
    // Returned, so a row stays pending until the lists have refetched.
    onSettled: () => invalidateUserMessages(queryClient),
  })
}
