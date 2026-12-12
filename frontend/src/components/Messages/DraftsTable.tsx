import { useQuery, useQueryClient } from "@tanstack/react-query"
import { useCallback, useMemo, useState } from "react"

import { UserMessagesService } from "@/client"
import { DataTable } from "@/components/Common/DataTable"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import { getDraftColumns } from "./draftColumns"
import { MessageDraftDialog } from "./MessageDraftDialog"
import {
  DRAFTS_PAGE_SIZE,
  draftActionKey,
  draftKeys,
} from "./messageDraftQueries"
import { PendingMessages } from "./PendingMessages"

interface DraftsTableProps {
  /** 1-based, as in the URL. */
  page: number
  onPageChange: (page: number) => void
}

/** S8 — the drafts waiting for the user's approval, on S2's table skeleton. */
export function DraftsTable({ page, onPageChange }: DraftsTableProps) {
  const queryClient = useQueryClient()
  const [openId, setOpenId] = useState<string | null>(null)

  const drafts = useQuery({
    queryKey: draftKeys.box(page),
    queryFn: () =>
      UserMessagesService.listUserMessageDrafts({
        status: "pending",
        skip: (page - 1) * DRAFTS_PAGE_SIZE,
        limit: DRAFTS_PAGE_SIZE,
      }),
  })
  const { data } = drafts
  const close = useCallback(() => setOpenId(null), [])

  const columns = useMemo(
    () => getDraftColumns({ onOpen: (draft) => setOpenId(draft.id) }),
    [],
  )

  return (
    <>
      {drafts.isError && data === undefined ? (
        <QueryErrorAlert
          error={drafts.error}
          fallback="Couldn't load the messages to approve."
          onRetry={() => drafts.refetch()}
        />
      ) : data === undefined ? (
        <PendingMessages />
      ) : (
        <DataTable
          columns={columns}
          data={data.data}
          getRowId={(row) => row.id}
          tableClassName="table-fixed"
          hideHeader
          itemLabel="messages"
          serverPagination={{
            pageIndex: page - 1,
            pageSize: DRAFTS_PAGE_SIZE,
            total: data.count,
            onPageChange: (pageIndex) => onPageChange(pageIndex + 1),
          }}
          emptyState={
            data.count > 0 ? (
              <span className="sr-only">Loading</span>
            ) : (
              <p className="mx-auto max-w-md py-6 text-sm whitespace-normal">
                Messages your agents prepare for you to approve appear here.
              </p>
            )
          }
          onRowClick={(row) => {
            // A row being declined is not a way into it.
            if (
              queryClient.isMutating({ mutationKey: draftActionKey(row.id) }) >
              0
            ) {
              return
            }
            setOpenId(row.id)
          }}
        />
      )}

      {openId && (
        <MessageDraftDialog
          key={openId}
          draftId={openId}
          initialMode="review"
          onClose={close}
        />
      )}
    </>
  )
}
