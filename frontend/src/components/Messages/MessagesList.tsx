import { useQuery, useQueryClient } from "@tanstack/react-query"
import { useNavigate } from "@tanstack/react-router"
import { useCallback, useMemo, useState } from "react"

import { type UserMessageListItem, UserMessagesService } from "@/client"
import {
  ArtifactSegments,
  type Segment,
} from "@/components/Artifacts/ArtifactSegments"
import { DataTable } from "@/components/Common/DataTable"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import useAuth from "@/hooks/useAuth"
import { DeleteMessageDialog } from "./DeleteMessageDialog"
import { DraftsTable } from "./DraftsTable"
import { MessagePrivacyNote } from "./MessagePrivacyNote"
import { getMessageColumns } from "./messageColumns"
import {
  MESSAGES_PAGE_SIZE,
  type MessageBox,
  type MessageView,
  messageKeys,
  useMessageCounts,
} from "./messageQueries"
import { PendingMessages } from "./PendingMessages"
import { messageActionKey } from "./useMessageAction"

/** "To approve" is the one segment with a count: its count is its content. */
function segments(drafts: number): Segment<MessageView>[] {
  return [
    { value: "inbox", label: "Inbox" },
    {
      value: "approve",
      label: "To approve",
      count: drafts > 0 ? drafts : undefined,
    },
    { value: "sent", label: "Sent" },
    { value: "archived", label: "Archived" },
  ]
}

const EMPTY: Record<MessageBox, string> = {
  inbox: "Messages people send you appear here.",
  sent: "Messages you send appear here.",
  archived:
    "Messages you archive, and those from people you muted, appear here.",
}

interface MessagesListProps {
  box: MessageView
  /** 1-based, as in the URL. */
  page: number
  /** Must be stable. */
  onNavigate: (box: MessageView, page: number) => void
}

/** The Messages page body: the box control and the chosen box's table. */
export function MessagesList({ box, page, onNavigate }: MessagesListProps) {
  const { drafts } = useMessageCounts()

  return (
    <div className="space-y-4">
      <div className="space-y-2">
        <ArtifactSegments
          label="Message box"
          segments={segments(drafts)}
          value={box}
          onChange={(next) => onNavigate(next, 1)}
        />
        <MessagePrivacyNote />
      </div>
      {box === "approve" ? (
        <DraftsTable
          page={page}
          onPageChange={(next) => onNavigate("approve", next)}
        />
      ) : (
        <MessagesTable box={box} page={page} onNavigate={onNavigate} />
      )}
    </div>
  )
}

function MessagesTable({
  box,
  page,
  onNavigate,
}: {
  box: MessageBox
  page: number
  onNavigate: (box: MessageBox, page: number) => void
}) {
  const { user } = useAuth()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const [deleteTarget, setDeleteTarget] = useState<UserMessageListItem | null>(
    null,
  )

  const messages = useQuery({
    queryKey: messageKeys.list(box, page),
    queryFn: () =>
      UserMessagesService.listUserMessages({
        box,
        skip: (page - 1) * MESSAGES_PAGE_SIZE,
        limit: MESSAGES_PAGE_SIZE,
      }),
  })
  const { data } = messages

  const userId = user?.id
  const columns = useMemo(
    () =>
      userId
        ? getMessageColumns({
            box,
            currentUserId: userId,
            onDelete: setDeleteTarget,
          })
        : null,
    [box, userId],
  )

  const goToPageIndex = useCallback(
    (pageIndex: number) => onNavigate(box, pageIndex + 1),
    [box, onNavigate],
  )

  return (
    <>
      {messages.isError && data === undefined ? (
        <QueryErrorAlert
          error={messages.error}
          fallback="Couldn't load your messages."
          onRetry={() => messages.refetch()}
        />
      ) : data === undefined || columns === null ? (
        <PendingMessages />
      ) : (
        <DataTable
          key={box}
          columns={columns}
          data={data.data}
          getRowId={(row) => row.id}
          tableClassName="table-fixed"
          hideHeader
          itemLabel="messages"
          serverPagination={{
            pageIndex: page - 1,
            pageSize: MESSAGES_PAGE_SIZE,
            total: data.count,
            onPageChange: goToPageIndex,
          }}
          emptyState={
            // Rows exist on an earlier page, which the table is stepping to.
            data.count > 0 ? (
              <span className="sr-only">Loading</span>
            ) : (
              <p className="mx-auto max-w-md py-6 text-sm whitespace-normal">
                {EMPTY[box]}
              </p>
            )
          }
          onRowClick={(row) => {
            // A row with a write in flight is not a way into it.
            if (
              queryClient.isMutating({
                mutationKey: messageActionKey(row.id),
              }) > 0
            ) {
              return
            }
            navigate({
              to: "/message/$messageId",
              params: { messageId: row.id },
            })
          }}
        />
      )}

      <DeleteMessageDialog
        message={deleteTarget}
        onClose={() => setDeleteTarget(null)}
      />
    </>
  )
}
