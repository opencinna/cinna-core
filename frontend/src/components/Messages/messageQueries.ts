import { type QueryClient, useQuery } from "@tanstack/react-query"

import {
  ApiError,
  type UserMessagePublic,
  UserMessagesService,
  type UserMessageThreadPublic,
} from "@/client"

export type MessageBox = "inbox" | "sent" | "archived"

/** What the Messages page shows: a box of messages, or the drafts to approve. */
export type MessageView = MessageBox | "approve"

export const MESSAGES_PAGE_SIZE = 30

/** Everything sits under one root, so a socket event refreshes it all. */
export const messageKeys = {
  all: ["user-messages"] as const,
  waiting: ["user-messages", "waiting"] as const,
  lists: ["user-messages", "list"] as const,
  list: (box: MessageBox, page: number) =>
    ["user-messages", "list", box, page] as const,
  detail: (id: string) => ["user-messages", "detail", id] as const,
  thread: (threadId: string) => ["user-messages", "thread", threadId] as const,
  mutes: ["user-messages", "mutes"] as const,
}

export function invalidateUserMessages(queryClient: QueryClient) {
  return queryClient.invalidateQueries({ queryKey: messageKeys.all })
}

/**
 * Puts a changed message into what is already loaded, without fetching the
 * conversation and its bodies again. The lists refresh.
 */
export function storeUserMessage(
  queryClient: QueryClient,
  message: UserMessagePublic,
) {
  queryClient.setQueryData(messageKeys.detail(message.id), message)
  queryClient.setQueryData<UserMessageThreadPublic>(
    messageKeys.thread(message.thread_id),
    (thread) =>
      thread && {
        ...thread,
        data: thread.data.map((m) => (m.id === message.id ? message : m)),
      },
  )
  void queryClient.invalidateQueries({ queryKey: messageKeys.lists })
  void queryClient.invalidateQueries({ queryKey: messageKeys.waiting })
}

/** Gone: deleted, never the caller's, or (422) not a message id at all. */
export function isMessageGone(error: unknown): boolean {
  return error instanceof ApiError && [404, 422].includes(error.status)
}

export interface MessageCounts {
  /** Inbox messages waiting for the user. */
  waiting: number
  /** Drafts waiting for the user's approval ("To approve"). */
  drafts: number
}

/**
 * The two numbers the sidebar, the page header and the "To approve" segment
 * show, from one fetch; 0 while unknown.
 */
export function useMessageCounts(): MessageCounts {
  const { data, isError } = useQuery({
    queryKey: messageKeys.waiting,
    queryFn: () =>
      UserMessagesService.listUserMessages({ box: "inbox", limit: 1 }),
    refetchInterval: 60_000,
  })
  if (isError || !data) return { waiting: 0, drafts: 0 }
  return {
    waiting: data.waiting_count,
    drafts: data.drafts_pending_count ?? 0,
  }
}

/** How many inbox messages wait for the user; 0 while unknown. */
export function useWaitingMessageCount(): number {
  return useMessageCounts().waiting
}

export function useMutedPeople(enabled = true) {
  return useQuery({
    queryKey: messageKeys.mutes,
    queryFn: () => UserMessagesService.listUserMessageMutes(),
    enabled,
  })
}
