import { Link } from "@tanstack/react-router"
import type { ReactNode } from "react"

import type { UserMessageDraftPublic } from "@/client"
import { RelativeTime } from "@/components/Common/RelativeTime"
import type { UserSelectValue } from "@/components/Common/UserSelectField"
import { Button } from "@/components/ui/button"
import { DialogFooter } from "@/components/ui/dialog"
import { LoadingButton } from "@/components/ui/loading-button"
import { PLAIN_SESSION_SEARCH } from "@/utils/sessionLink"
import { ActionErrorAlert } from "./ActionErrorAlert"
import { DraftFilesAndBody, DraftSummary, DraftTo } from "./MessageDraftContent"
import { DraftPrivacyNote } from "./MessagePrivacyNote"
import { type DraftActionKind, needsRecipient } from "./messageDraftQueries"

interface MessageDraftReviewProps {
  draft: UserMessageDraftPublic
  chosen: UserSelectValue | null
  onChoose: (value: UserSelectValue) => void
  pending: DraftActionKind | undefined
  errorText: string | null
  toFieldId: string
  onDecline: () => void
  onEdit: () => void
  onSend: () => void
}

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex min-w-0 gap-3 text-sm">
      <dt className="w-20 shrink-0 text-muted-foreground">{label}</dt>
      <dd className="min-w-0 truncate">{children}</dd>
    </div>
  )
}

/** S8's review body: the facts, the whole message, and the decision. */
export function MessageDraftReview({
  draft,
  chosen,
  onChoose,
  pending,
  errorText,
  toFieldId,
  onDecline,
  onEdit,
  onSend,
}: MessageDraftReviewProps) {
  const busy = pending !== undefined
  const canSend = !needsRecipient(draft) || chosen !== null

  return (
    <div className="min-w-0 space-y-4">
      <dl className="space-y-1">
        <Fact label="Expires">
          <RelativeTime timestamp={draft.expires_at} showTooltip />
        </Fact>
        {draft.session_id && (
          <Fact label="Chat">
            <Link
              to="/session/$sessionId"
              params={{ sessionId: draft.session_id }}
              search={PLAIN_SESSION_SEARCH}
              className="hover:underline"
            >
              Open the chat
            </Link>
          </Fact>
        )}
      </dl>

      <DraftTo
        draft={draft}
        candidates={draft.candidates}
        chosen={chosen}
        onChoose={onChoose}
        fieldId={toFieldId}
        disabled={busy}
      />
      <DraftSummary summary={draft.summary} />
      <DraftFilesAndBody draft={draft} body={draft.body} />

      {errorText && <ActionErrorAlert text={errorText} />}

      <DialogFooter className="flex-col gap-2 md:flex-row md:items-center md:justify-between">
        <DraftPrivacyNote />
        <div className="flex flex-col-reverse gap-2 md:flex-row">
          <LoadingButton
            variant="ghost"
            loading={pending === "decline"}
            disabled={busy}
            onClick={onDecline}
          >
            {pending === "decline" ? "Declining…" : "Decline"}
          </LoadingButton>
          <Button variant="outline" disabled={busy} onClick={onEdit}>
            Edit
          </Button>
          <LoadingButton
            loading={pending === "send"}
            disabled={busy || !canSend}
            onClick={onSend}
          >
            {pending === "send" ? "Sending…" : "Send"}
          </LoadingButton>
        </div>
      </DialogFooter>
    </div>
  )
}
