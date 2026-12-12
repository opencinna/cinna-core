import { useQueryClient } from "@tanstack/react-query"
import { Link } from "@tanstack/react-router"
import {
  CheckCircle2,
  ChevronDown,
  CircleSlash,
  Clock,
  Mail,
  Send,
  TimerOff,
} from "lucide-react"
import {
  type ReactNode,
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
} from "react"

import type { UserMessageDraftListItem } from "@/client"
import {
  formatRelativeTimestamp,
  RelativeTime,
} from "@/components/Common/RelativeTime"
import type { UserSelectValue } from "@/components/Common/UserSelectField"
import { ActionErrorAlert } from "@/components/Messages/ActionErrorAlert"
import {
  DraftFilesAndBody,
  DraftSummary,
  DraftTo,
  draftTitle,
  recipientName,
} from "@/components/Messages/MessageDraftContent"
import { MessageDraftDialog } from "@/components/Messages/MessageDraftDialog"
import { DraftPrivacyNote } from "@/components/Messages/MessagePrivacyNote"
import {
  type DraftActionVariables,
  draftErrorCopy,
  draftKeys,
  expiresSoon,
  isDraftGone,
  needsRecipient,
  useDraft,
  useDraftAction,
} from "@/components/Messages/messageDraftQueries"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { LoadingButton } from "@/components/ui/loading-button"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { cn } from "@/lib/utils"
import { plural } from "@/utils/format"
import { CARD_CLASS, StatusLine } from "./CapabilityCardParts"

/** The one line a decided draft collapses to. */
function FinalLine({ draft }: { draft: UserMessageDraftListItem }) {
  switch (draft.status) {
    case "sent": {
      const name = draft.recipient ? recipientName(draft.recipient) : draft.to
      return (
        <StatusLine
          icon={<CheckCircle2 className="h-3.5 w-3.5 text-success" />}
        >
          Sent to {name}
          {draft.decided_at && (
            <>
              {" · "}
              <RelativeTime timestamp={draft.decided_at} showTooltip />
            </>
          )}
          {draft.edited && " · edited before sending"}
          {draft.message_id && (
            <>
              {" · "}
              <Link
                to="/message/$messageId"
                params={{ messageId: draft.message_id }}
                className="hover:underline"
              >
                Open message
              </Link>
            </>
          )}
        </StatusLine>
      )
    }
    case "declined":
      return (
        <StatusLine
          icon={<CircleSlash className="h-3.5 w-3.5 text-muted-foreground" />}
        >
          Declined — it was not sent.
        </StatusLine>
      )
    default:
      return (
        <StatusLine
          icon={<TimerOff className="h-3.5 w-3.5 text-muted-foreground" />}
        >
          Expired — it wasn't sent within 7 days.
        </StatusLine>
      )
  }
}

/** A 404 on the draft: purged, or not the viewer's. */
export function DraftUnavailableLine() {
  return (
    <div
      className={cn(
        CARD_CLASS,
        "flex items-center gap-2 space-y-0 text-xs text-muted-foreground",
      )}
    >
      <Mail className="h-3.5 w-3.5 shrink-0" />
      This message draft is no longer available.
    </div>
  )
}

/**
 * S6 — a message an agent prepared, in the chat that prepared it: who it
 * goes to, what it says, and the decision. Pending, it is the full card;
 * decided, one line that opens to the content on request.
 */
export function MessageDraftCard({ item }: { item: UserMessageDraftListItem }) {
  const queryClient = useQueryClient()
  const containerRef = useRef<HTMLDivElement>(null)
  const toFieldId = useId()
  const bodyId = useId()
  const [chosen, setChosen] = useState<UserSelectValue | null>(null)
  const [forcePicker, setForcePicker] = useState(false)
  const [bodyOpen, setBodyOpen] = useState(false)
  const [expanded, setExpanded] = useState(false)
  const [editing, setEditing] = useState(false)
  const [errorText, setErrorText] = useState<string | null>(null)

  const pendingStatus = item.status === "pending"
  const detail = useDraft(item.id, pendingStatus || expanded)
  // The list and the detail refresh on the same events; the newer one speaks.
  const draft =
    detail.data && detail.data.updated_at >= item.updated_at
      ? detail.data
      : item
  const isPending = draft.status === "pending"
  const action = useDraftAction(item.id)
  const running = action.isPending ? action.variables?.kind : undefined

  // A decision unmounts the button that had focus; the card takes it (R21).
  const lastStatus = useRef(draft.status)
  useEffect(() => {
    if (lastStatus.current === draft.status) return
    lastStatus.current = draft.status
    if (document.activeElement === document.body) containerRef.current?.focus()
  }, [draft.status])

  const closeEditor = useCallback(() => setEditing(false), [])

  if (isDraftGone(detail.error)) return <DraftUnavailableLine />

  const title = draftTitle(draft)
  const files = draft.files?.length ?? 0
  const body = detail.data?.body

  const run = (variables: DraftActionVariables) => {
    setErrorText(null)
    action.mutate(variables, {
      onError: (error) => {
        const copy = draftErrorCopy(
          error,
          variables.kind,
          chosen?.label || draft.recipient?.name || draft.recipient?.email,
        )
        setErrorText(copy.text)
        if (copy.next === "refetch" || copy.next === "gone") {
          void queryClient.invalidateQueries({ queryKey: draftKeys.all })
        } else if (copy.next === "pickRecipient") {
          setChosen(null)
          setForcePicker(true)
        } else if (copy.next === "focusTo") {
          document.getElementById(toFieldId)?.focus()
        }
      },
    })
  }

  const frame = (children: ReactNode) => (
    // biome-ignore lint/a11y/useSemanticElements: a chat card, not a form; a fieldset would bring form semantics and its own border and layout quirks.
    <div
      ref={containerRef}
      role="group"
      aria-label={`Message to approve: ${title}`}
      tabIndex={-1}
      className={`${CARD_CLASS} outline-none focus-visible:ring-2 focus-visible:ring-ring`}
    >
      {children}
    </div>
  )

  // Outside both branches: a send from the editor flips the card to its
  // final line while the dialog is still landing.
  const editor = editing && (
    <MessageDraftDialog
      draftId={item.id}
      initialMode="edit"
      initialChosen={chosen}
      onClose={closeEditor}
    />
  )

  if (!isPending) {
    return (
      <>
        {frame(
          <>
            <div className="flex min-w-0 items-start gap-2">
              <div className="min-w-0 flex-1">
                <FinalLine draft={draft} />
              </div>
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    variant="ghost"
                    size="icon"
                    className="-my-1 h-7 w-7 shrink-0"
                    aria-expanded={expanded}
                    aria-label={
                      expanded ? "Hide the message" : "Show the message"
                    }
                    onClick={() => setExpanded((open) => !open)}
                  >
                    <ChevronDown
                      className={cn(
                        "h-4 w-4 transition-transform",
                        expanded && "rotate-180",
                      )}
                    />
                  </Button>
                </TooltipTrigger>
                <TooltipContent side="top" className="text-xs">
                  {expanded ? "Hide the message" : "Show the message"}
                </TooltipContent>
              </Tooltip>
            </div>
            {expanded && (
              <div className="space-y-2 border-t pt-2">
                <p className="font-medium break-words">{title}</p>
                <DraftTo draft={draft} chosen={null} />
                <DraftSummary summary={draft.summary} />
                <div className="max-h-[60vh] overflow-y-auto pr-2">
                  <DraftFilesAndBody draft={draft} body={body} />
                </div>
              </div>
            )}
          </>,
        )}
        {editor}
      </>
    )
  }

  const canSend = (!needsRecipient(draft) && !forcePicker) || chosen !== null
  const busy = running !== undefined

  return (
    <>
      {frame(
        <>
          <div className="flex min-w-0 items-center gap-2">
            <Mail className="h-4 w-4 shrink-0 text-muted-foreground" />
            <span className="min-w-0 truncate font-medium">{title}</span>
            {draft.edited && (
              <Badge variant="outline" className="h-5 shrink-0">
                Edited
              </Badge>
            )}
          </div>
          <DraftTo
            draft={draft}
            candidates={detail.data?.candidates}
            chosen={chosen}
            onChoose={(value) => {
              setChosen(value)
              setErrorText(null)
            }}
            fieldId={toFieldId}
            disabled={busy}
            forcePicker={forcePicker}
          />
          <DraftSummary summary={draft.summary} clamp />
          <div className="space-y-2">
            <Button
              variant="link"
              size="sm"
              className="h-auto p-0"
              aria-expanded={bodyOpen}
              aria-controls={bodyId}
              onClick={() => setBodyOpen((open) => !open)}
            >
              {bodyOpen ? "Hide the full message" : "Show the full message"}
              {files > 0 && ` · ${plural(files, "file")}`}
            </Button>
            {bodyOpen && (
              <div id={bodyId} className="max-h-[60vh] overflow-y-auto pr-2">
                <DraftFilesAndBody draft={draft} body={body} />
              </div>
            )}
          </div>
          {expiresSoon(draft.expires_at) && (
            <StatusLine icon={<Clock className="h-3.5 w-3.5 text-warning" />}>
              Expires {formatRelativeTimestamp(draft.expires_at) ?? "soon"}{" "}
              unless you send it.
            </StatusLine>
          )}
          <DraftPrivacyNote />
          {errorText && <ActionErrorAlert text={errorText} />}
          <div className="flex flex-wrap items-center gap-2">
            <LoadingButton
              size="sm"
              loading={running === "send"}
              disabled={busy || !canSend}
              onClick={() =>
                run({
                  kind: "send",
                  edits: chosen ? { recipient_id: chosen.userId } : {},
                })
              }
            >
              {running !== "send" && <Send />}
              {running === "send" ? "Sending…" : "Send"}
            </LoadingButton>
            <Button
              size="sm"
              variant="outline"
              disabled={busy}
              onClick={() => {
                setErrorText(null)
                setEditing(true)
              }}
            >
              Edit
            </Button>
            <LoadingButton
              size="sm"
              variant="ghost"
              loading={running === "decline"}
              disabled={busy}
              onClick={() => run({ kind: "decline" })}
            >
              {running === "decline" ? "Declining…" : "Decline"}
            </LoadingButton>
          </div>
        </>,
      )}
      {editor}
    </>
  )
}
