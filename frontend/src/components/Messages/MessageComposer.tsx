import { useMutation, useQueryClient } from "@tanstack/react-query"
import { useBlocker } from "@tanstack/react-router"
import { AlertCircle } from "lucide-react"
import { type RefObject, useEffect, useId, useRef, useState } from "react"

import {
  ApiError,
  type UserMessageParticipant,
  UserMessagesService,
} from "@/client"
import { Alert, AlertDescription } from "@/components/ui/alert"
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
import { Button } from "@/components/ui/button"
import { Label } from "@/components/ui/label"
import { LoadingButton } from "@/components/ui/loading-button"
import { Textarea } from "@/components/ui/textarea"
import useCustomToast from "@/hooks/useCustomToast"
import { MessagePrivacyNote } from "./MessagePrivacyNote"
import { BODY_MAX_BYTES, replyContent } from "./messageFormat"
import { invalidateUserMessages } from "./messageQueries"

interface Refusal {
  text: string
  /** Sending again cannot work, so it is off and the reason stays up. */
  final?: boolean
}

function refusalFor(error: unknown, name: string): Refusal {
  const status = error instanceof ApiError ? error.status : null
  if (status === 429) {
    return { text: "You've sent too many messages. Try again later." }
  }
  if (status === 404) {
    const body = (error as ApiError).body as { detail?: unknown } | undefined
    return {
      text:
        body?.detail === "recipient_unavailable"
          ? `${name}'s account is no longer active, so this reply can't be sent.`
          : "This message is gone, so you can't reply to it.",
      final: true,
    }
  }
  if (status === 409) {
    return {
      text: "An earlier version of this reply was already sent. Check the conversation before sending this one.",
    }
  }
  return { text: "Couldn't send the reply. Try again." }
}

interface MessageComposerProps {
  messageId: string
  messageTitle: string
  person: UserMessageParticipant
  textareaRef: RefObject<HTMLTextAreaElement | null>
  /** Sent, cancelled or discarded. */
  onClose: () => void
}

/** The reply, docked under the message. It keeps its draft until told not to. */
export function MessageComposer({
  messageId,
  messageTitle,
  person,
  textareaRef,
  onClose,
}: MessageComposerProps) {
  const [text, setText] = useState("")
  const [refusal, setRefusal] = useState<Refusal | null>(null)
  const [confirmDiscard, setConfirmDiscard] = useState(false)
  // One per composed reply, kept across retries so none is sent twice.
  const clientRef = useRef(crypto.randomUUID())
  const queryClient = useQueryClient()
  const { showSuccessToast } = useCustomToast()
  const id = useId()

  useEffect(() => textareaRef.current?.focus(), [textareaRef])

  const send = useMutation({
    mutationFn: () =>
      UserMessagesService.sendUserMessage({
        formData: {
          payload: JSON.stringify({
            client_ref: clientRef.current,
            recipient_id: person.id,
            reply_to: messageId,
            ...replyContent(messageTitle, text),
          }),
        },
      }),
    onMutate: () => setRefusal(null),
    onSuccess: () => {
      showSuccessToast("Reply sent")
      void invalidateUserMessages(queryClient)
      onClose()
    },
    onError: (error) => {
      if (error instanceof ApiError && error.status === 409) {
        clientRef.current = crypto.randomUUID()
        void invalidateUserMessages(queryClient)
      }
      setRefusal(refusalFor(error, person.name))
    },
  })

  const dirty = text.trim() !== ""
  const tooLong = new TextEncoder().encode(text.trim()).length > BODY_MAX_BYTES
  const canSend = dirty && !tooLong && !refusal?.final && !send.isPending

  const blocker = useBlocker({
    shouldBlockFn: () => dirty,
    enableBeforeUnload: dirty,
    withResolver: true,
  })
  // A reply on its way can't be taken back, so leaving waits without asking.
  const blockedBySend = blocker.status === "blocked" && send.isPending
  const leaving = blocker.status === "blocked" && !send.isPending
  useEffect(() => {
    if (blockedBySend) blocker.reset?.()
  }, [blockedBySend, blocker.reset])

  const cancel = () => {
    if (send.isPending) return
    if (dirty) setConfirmDiscard(true)
    else onClose()
  }

  return (
    <>
      <section
        aria-label="Reply"
        className="shrink-0 border-t bg-background px-6 py-4 md:px-8"
      >
        <div className="mx-auto w-full max-w-3xl space-y-3">
          {refusal && (
            <Alert variant="destructive">
              <AlertCircle />
              <AlertDescription>{refusal.text}</AlertDescription>
            </Alert>
          )}
          <div className="space-y-2">
            <Label htmlFor={id} className="block break-words">
              Reply to {person.name}
            </Label>
            <Textarea
              ref={textareaRef}
              id={id}
              rows={4}
              value={text}
              placeholder="Write a reply"
              className="max-h-[40vh] min-h-24 overflow-y-auto field-sizing-content"
              readOnly={send.isPending}
              aria-invalid={tooLong}
              aria-describedby={tooLong ? `${id}-error` : undefined}
              onChange={(e) => {
                setText(e.target.value)
                setRefusal((prev) => (prev?.final ? prev : null))
              }}
              onKeyDown={(e) => {
                // Enter and Escape belong to an input method while it composes.
                if (e.nativeEvent.isComposing) return
                if (e.key === "Escape") {
                  cancel()
                } else if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
                  e.preventDefault()
                  if (canSend) send.mutate()
                }
              }}
            />
            {tooLong && (
              <p id={`${id}-error`} className="text-xs text-destructive">
                This reply is too long. The limit is 200 KB.
              </p>
            )}
          </div>
          <div className="flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
            <MessagePrivacyNote />
            <div className="flex shrink-0 justify-end gap-2">
              <Button
                variant="ghost"
                size="sm"
                disabled={send.isPending}
                onClick={cancel}
              >
                Cancel
              </Button>
              <LoadingButton
                size="sm"
                loading={send.isPending}
                disabled={!canSend}
                onClick={() => send.mutate()}
              >
                {send.isPending ? "Sending…" : "Send"}
              </LoadingButton>
            </div>
          </div>
        </div>
      </section>

      <AlertDialog
        open={confirmDiscard || leaving}
        onOpenChange={(open) => {
          if (open) return
          setConfirmDiscard(false)
          blocker.reset?.()
        }}
      >
        <AlertDialogContent
          onCloseAutoFocus={(e) => {
            e.preventDefault()
            textareaRef.current?.focus()
          }}
        >
          <AlertDialogHeader>
            <AlertDialogTitle>Discard this reply?</AlertDialogTitle>
            <AlertDialogDescription>
              Your text will be lost.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Keep writing</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              onClick={(e) => {
                // Closing the dialog would count as keeping the text.
                e.preventDefault()
                if (blocker.status === "blocked") blocker.proceed()
                else onClose()
              }}
            >
              Discard reply
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}
