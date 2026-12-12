import { useQueryClient } from "@tanstack/react-query"
import { useNavigate } from "@tanstack/react-router"
import { useCallback, useEffect, useId, useRef, useState } from "react"

import type { UserMessageDraftPublic, UserMessagePublic } from "@/client"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import { RelativeTime } from "@/components/Common/RelativeTime"
import type { UserSelectValue } from "@/components/Common/UserSelectField"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Skeleton } from "@/components/ui/skeleton"
import useCustomToast from "@/hooks/useCustomToast"
import { draftTitle } from "./MessageDraftContent"
import { MessageDraftEditForm } from "./MessageDraftEditForm"
import { MessageDraftReview } from "./MessageDraftReview"
import {
  type DraftActionVariables,
  draftErrorCopy,
  draftKeys,
  isDraftGone,
  useDraft,
  useDraftAction,
} from "./messageDraftQueries"

export type DraftDialogMode = "review" | "edit"

interface MessageDraftDialogProps {
  draftId: string
  /** `edit` from the chat card (S7), `review` from "To approve" (S8). */
  initialMode: DraftDialogMode
  /** A recipient already picked on the card, carried into the editor. */
  initialChosen?: UserSelectValue | null
  onClose: () => void
}

/**
 * S7 / S8's dialog: one draft, reviewed or edited. From the box it opens in
 * review and switches to the editor in place (Cancel goes back), so no dialog
 * ever opens a second one. Mount it only while open.
 */
export function MessageDraftDialog({
  draftId,
  initialMode,
  initialChosen = null,
  onClose,
}: MessageDraftDialogProps) {
  const queryClient = useQueryClient()
  const navigate = useNavigate()
  const { showSuccessToast, showErrorToast } = useCustomToast()
  const toFieldId = useId()
  const [mode, setMode] = useState<DraftDialogMode>(initialMode)
  const [chosen, setChosen] = useState<UserSelectValue | null>(initialChosen)
  const [errorText, setErrorText] = useState<string | null>(null)
  const [dirty, setDirty] = useState(false)
  // Where a confirmed discard goes: back to review, or out of the dialog.
  const [discardThen, setDiscardThen] = useState<"back" | "close" | null>(null)
  // Set while this dialog's own send or decline runs, so the watcher below
  // does not read its own decision as one made elsewhere.
  const acting = useRef(false)

  const detail = useDraft(draftId)
  const draft = detail.data
  const action = useDraftAction(draftId)
  const pending = action.isPending ? action.variables?.kind : undefined

  // Decided elsewhere (the chat card, another device) or found expired on a
  // refetch: there is nothing left to do here.
  const status = draft?.status
  useEffect(() => {
    if (!status || status === "pending" || acting.current) return
    showErrorToast(
      errorText ||
        (status === "expired"
          ? "This message expired before it was sent. Nothing was sent."
          : "This message was already sent or declined."),
    )
    onClose()
  }, [status, errorText, onClose, showErrorToast])

  const gone = isDraftGone(detail.error)
  useEffect(() => {
    if (!gone) return
    showErrorToast("This message is no longer available.")
    onClose()
  }, [gone, onClose, showErrorToast])

  const leaveEdit = useCallback(() => {
    setErrorText(null)
    setDirty(false)
    if (initialMode === "edit") onClose()
    else setMode("review")
  }, [initialMode, onClose])

  const askToClose = () => {
    if (pending) return
    if (mode === "edit" && dirty) setDiscardThen("close")
    else onClose()
  }

  const run = (variables: DraftActionVariables, name?: string) => {
    setErrorText(null)
    acting.current = variables.kind !== "save"
    action.mutate(variables, {
      onSuccess: ({ message }) => {
        if (variables.kind === "send") {
          showSent(message)
        } else if (variables.kind === "decline") {
          showSuccessToast("Message declined")
        } else {
          showSuccessToast("Changes saved")
        }
        onClose()
      },
      onError: (error) => {
        acting.current = false
        const copy = draftErrorCopy(error, variables.kind, name)
        if (copy.next === "gone") {
          showErrorToast(copy.text)
          onClose()
          return
        }
        setErrorText(copy.text)
        if (copy.next === "refetch") {
          void queryClient.invalidateQueries({
            queryKey: draftKeys.detail(draftId),
          })
        } else if (copy.next === "pickRecipient") {
          setMode("edit")
        } else if (copy.next === "focusTo") {
          document.getElementById(toFieldId)?.focus()
        }
      },
    })
  }

  const showSent = (message: UserMessagePublic | undefined) => {
    showSuccessToast(
      "Message sent",
      message && {
        action: {
          label: "Open message",
          onClick: () =>
            void navigate({
              to: "/message/$messageId",
              params: { messageId: message.id },
            }),
        },
      },
    )
  }

  // For "{name}'s account is no longer active".
  const nameOf = (d: UserMessageDraftPublic) =>
    chosen?.label || d.recipient?.name || d.recipient?.email

  return (
    <>
      <Dialog open onOpenChange={(open) => !open && askToClose()}>
        <DialogContent
          className="max-h-[85vh] overflow-y-auto overflow-x-hidden sm:max-w-2xl [&>*]:min-w-0"
          // The first focusable control is a tooltipped download button (R18).
          onOpenAutoFocus={(e) => {
            if (mode !== "review") return
            e.preventDefault()
            ;(e.currentTarget as HTMLElement | null)?.focus()
          }}
        >
          <DialogHeader>
            <DialogTitle className="break-words">
              {mode === "edit"
                ? "Edit message"
                : draft
                  ? draftTitle(draft)
                  : "Message to approve"}
            </DialogTitle>
            <DialogDescription>
              {mode === "edit" ? (
                `Prepared by ${draft?.source_label || "an agent"}. Nothing is sent until you press Send.`
              ) : draft ? (
                <>
                  Prepared by {draft.source_label || "an agent"} ·{" "}
                  <RelativeTime timestamp={draft.created_at} showTooltip />
                </>
              ) : (
                "Loading the message."
              )}
            </DialogDescription>
          </DialogHeader>

          {draft ? (
            mode === "edit" ? (
              <MessageDraftEditForm
                draft={draft}
                chosen={chosen}
                pending={pending}
                errorText={errorText}
                toFieldId={toFieldId}
                onDirtyChange={setDirty}
                onCancel={() => {
                  if (dirty) setDiscardThen("back")
                  else leaveEdit()
                }}
                onSave={(edits) => run({ kind: "save", edits }, nameOf(draft))}
                onSend={(edits) => run({ kind: "send", edits }, nameOf(draft))}
              />
            ) : (
              <MessageDraftReview
                draft={draft}
                chosen={chosen}
                onChoose={setChosen}
                pending={pending}
                errorText={errorText}
                toFieldId={toFieldId}
                onDecline={() => run({ kind: "decline" })}
                onEdit={() => {
                  setErrorText(null)
                  setMode("edit")
                }}
                onSend={() =>
                  run(
                    {
                      kind: "send",
                      edits: chosen ? { recipient_id: chosen.userId } : {},
                    },
                    nameOf(draft),
                  )
                }
              />
            )
          ) : detail.isError && !gone ? (
            <QueryErrorAlert
              error={detail.error}
              fallback="Couldn't load this message."
              onRetry={() => detail.refetch()}
            />
          ) : (
            <div className="space-y-3">
              <Skeleton className="h-4 w-48" />
              <Skeleton className="h-4 w-full" />
              <Skeleton className="h-4 w-2/3" />
            </div>
          )}
        </DialogContent>
      </Dialog>

      <AlertDialog
        open={discardThen !== null}
        onOpenChange={(open) => !open && setDiscardThen(null)}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Discard your changes?</AlertDialogTitle>
            <AlertDialogDescription>
              Your edits to this message will be lost.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Keep editing</AlertDialogCancel>
            <AlertDialogAction
              onClick={discardThen === "close" ? onClose : leaveEdit}
            >
              Discard changes
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}
