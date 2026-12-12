import { useQuery, useQueryClient } from "@tanstack/react-query"
import { useNavigate } from "@tanstack/react-router"
import { useCallback, useEffect, useRef, useState } from "react"

import {
  type UserMessageParticipant,
  type UserMessagePublic,
  UserMessagesService,
} from "@/client"
import NotFound from "@/components/Common/NotFound"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import useAuth from "@/hooks/useAuth"
import { usePageHeader } from "@/routes/_layout"
import { ConversationRows } from "./ConversationRows"
import { DeleteMessageDialog } from "./DeleteMessageDialog"
import { MakeTaskDialog } from "./MakeTaskDialog"
import { MessageComposer } from "./MessageComposer"
import { MessageFiles, messageFileDownload } from "./MessageFiles"
import { MessageMarkdown } from "./MessageMarkdown"
import { MessagePageHeader } from "./MessagePageHeader"
import { isUnread, otherPerson, summaryRepeatsBody } from "./messageFormat"
import { isMessageGone, messageKeys, storeUserMessage } from "./messageQueries"
import { OpenWithAgentDialog } from "./OpenWithAgentDialog"
import { OriginLine } from "./OriginLine"
import { usePendingMessageAction } from "./useMessageAction"

/** Opening a received message marks it read, once. A failure is silent. */
function useMarkRead(message: UserMessagePublic | undefined, userId?: string) {
  const queryClient = useQueryClient()
  const asked = useRef(false)
  const unreadId =
    message && userId && isUnread(message, userId) ? message.id : null

  useEffect(() => {
    if (!unreadId || asked.current) return
    asked.current = true
    UserMessagesService.updateUserMessage({
      messageId: unreadId,
      requestBody: { read: true },
    })
      .then((read) => storeUserMessage(queryClient, read))
      .catch(() => undefined)
  }, [unreadId, queryClient])
}

function MessageSkeleton() {
  return (
    <div className="space-y-3">
      <Skeleton className="h-4 w-full" />
      <Skeleton className="h-4 w-full" />
      <Skeleton className="h-4 w-2/3" />
    </div>
  )
}

/** One message: the conversation around it, its content, and the reply. */
export function MessagePage({ messageId }: { messageId: string }) {
  const { user } = useAuth()
  const userId = user?.id
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const { setHeaderContent } = usePageHeader()
  // Who the open reply is to: kept, as their account may go while it is written.
  const [replyTo, setReplyTo] = useState<UserMessageParticipant | null>(null)
  const replying = replyTo !== null
  const [deleteOpen, setDeleteOpen] = useState(false)
  const [handOff, setHandOff] = useState<"agent" | "task" | null>(null)
  const [deleted, setDeleted] = useState(false)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const contentRef = useRef<HTMLDivElement>(null)

  // From the moment a delete starts the message is not asked for again, or
  // "not found" would flash before the page is left.
  const deleting = usePendingMessageAction(messageId) === "delete"
  const detail = useQuery({
    queryKey: messageKeys.detail(messageId),
    queryFn: () => UserMessagesService.getUserMessage({ messageId }),
    enabled: !deleting && !deleted,
    retry: (count, error) => !isMessageGone(error) && count < 2,
  })
  const message = detail.data

  const threadId = message?.thread_id
  const thread = useQuery({
    queryKey: messageKeys.thread(threadId ?? ""),
    queryFn: () =>
      UserMessagesService.getUserMessageThread({ threadId: threadId ?? "" }),
    enabled: threadId !== undefined,
    retry: (count, error) => !isMessageGone(error) && count < 2,
  })

  // Not while either loads: the answer would overwrite the new read mark.
  const loading = detail.isFetching || thread.isFetching
  useMarkRead(loading ? undefined : message, userId)

  // A reply being written outlives its message.
  const gone = isMessageGone(detail.error) && !replying && !deleting && !deleted

  const toList = useCallback(
    () => void navigate({ to: "/messages" }),
    [navigate],
  )
  const person = message && userId ? otherPerson(message, userId) : null
  const openReply = useCallback(() => {
    setReplyTo((open) => open ?? person)
    textareaRef.current?.focus()
  }, [person])
  const openDelete = useCallback(() => setDeleteOpen(true), [])
  const openWithAgent = useCallback(() => setHandOff("agent"), [])
  const openMakeTask = useCallback(() => setHandOff("task"), [])
  const closeHandOff = useCallback(() => setHandOff(null), [])

  // After a delete: to the list at once, where an open reply first asks about
  // its text, and again when that reply is let go of.
  // biome-ignore lint/correctness/useExhaustiveDependencies: closing the reply runs it again
  useEffect(() => {
    if (deleted) toList()
  }, [deleted, replying, toList])

  const deletedRef = useRef(false)
  useEffect(
    () => () => {
      if (deletedRef.current) {
        queryClient.removeQueries({ queryKey: messageKeys.detail(messageId) })
      }
    },
    [queryClient, messageId],
  )

  useEffect(() => {
    if (message && userId && !gone) {
      setHeaderContent(
        <MessagePageHeader
          key={message.id}
          message={message}
          currentUserId={userId}
          onReply={openReply}
          onDelete={openDelete}
          onArchived={toList}
          onOpenWithAgent={openWithAgent}
          onMakeTask={openMakeTask}
        />,
      )
    } else {
      setHeaderContent(
        detail.isError ? null : <Skeleton className="h-5 w-48" />,
      )
    }
    return () => setHeaderContent(null)
  }, [
    message,
    userId,
    gone,
    detail.isError,
    openReply,
    openDelete,
    openWithAgent,
    openMakeTask,
    toList,
    setHeaderContent,
  ])

  if (gone) {
    return (
      <NotFound
        inline
        title="Message not found"
        message="It doesn't exist, or you deleted it."
        fallbackPath="/messages"
      />
    )
  }

  const messages = thread.data?.data ?? []
  const index = messages.findIndex((m) => m.id === messageId)
  const earlier = index > 0 ? messages.slice(0, index) : []
  const later = index >= 0 ? messages.slice(index + 1) : []

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div
        ref={contentRef}
        tabIndex={-1}
        className="min-h-0 flex-1 overflow-y-auto p-6 outline-none md:p-8"
      >
        <div className="mx-auto w-full min-w-0 max-w-3xl space-y-6">
          {message && userId ? (
            <>
              {thread.isError && thread.data === undefined && (
                <p className="text-sm text-muted-foreground">
                  Couldn't load the conversation.{" "}
                  <Button
                    variant="link"
                    size="sm"
                    className="h-auto p-0"
                    onClick={() => thread.refetch()}
                  >
                    Retry
                  </Button>
                </p>
              )}
              <ConversationRows
                side="earlier"
                messages={earlier}
                currentUserId={userId}
              />
              <OriginLine message={message} />
              {!summaryRepeatsBody(message) && (
                <p className="text-sm break-words whitespace-pre-wrap">
                  {message.summary}
                </p>
              )}
              <MessageFiles
                files={message.files ?? []}
                download={messageFileDownload(message.id)}
              />
              {message.body.trim() && (
                <MessageMarkdown
                  content={message.body}
                  className="prose prose-sm max-w-none break-words dark:prose-invert [&_p]:whitespace-pre-wrap"
                />
              )}
              <ConversationRows
                side="later"
                messages={later}
                currentUserId={userId}
              />
            </>
          ) : detail.isError ? (
            <QueryErrorAlert
              error={detail.error}
              fallback="Couldn't load this message."
              onRetry={() => detail.refetch()}
            />
          ) : (
            <MessageSkeleton />
          )}
        </div>
      </div>

      {replyTo && message && (
        <MessageComposer
          messageId={message.id}
          messageTitle={message.title}
          person={replyTo}
          textareaRef={textareaRef}
          onClose={() => {
            setReplyTo(null)
            contentRef.current?.focus()
          }}
        />
      )}

      {handOff === "agent" && message && (
        <OpenWithAgentDialog message={message} onClose={closeHandOff} />
      )}
      {handOff === "task" && message && (
        <MakeTaskDialog messageId={message.id} onClose={closeHandOff} />
      )}

      <DeleteMessageDialog
        message={deleteOpen && message ? message : null}
        onClose={() => setDeleteOpen(false)}
        onDeleted={() => {
          deletedRef.current = true
          setDeleted(true)
        }}
      />
    </div>
  )
}
