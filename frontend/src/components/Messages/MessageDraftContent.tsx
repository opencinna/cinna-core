import type { ReactNode } from "react"

import type { UserMessageDraftListItem, UserMessageParticipant } from "@/client"
import {
  UserSelectField,
  type UserSelectValue,
} from "@/components/Common/UserSelectField"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { cn } from "@/lib/utils"
import { filesRouteDownload, MessageFiles } from "./MessageFiles"
import { MessageMarkdown } from "./MessageMarkdown"
import { needsRecipient } from "./messageDraftQueries"

/**
 * The shared blocks of a draft's content (UI spec › Shared: draft content):
 * the chat card and the "To approve" dialog render a draft through these, so
 * the two cannot drift.
 */

export function draftTitle(draft: Pick<UserMessageDraftListItem, "title">) {
  return draft.title || "Untitled message"
}

export function recipientName(person: UserMessageParticipant) {
  return person.name || person.email
}

interface DraftToProps {
  draft: UserMessageDraftListItem
  candidates?: UserMessageParticipant[]
  /** The recipient picked on this surface, not saved yet. */
  chosen: UserSelectValue | null
  /** Absent: read-only (a decided draft). */
  onChoose?: (value: UserSelectValue) => void
  /** The picker trigger's id, for focus after `recipient_required`. */
  fieldId?: string
  disabled?: boolean
  /** Show the picker even for a settled recipient (their account went). */
  forcePicker?: boolean
}

/** Block 1 — who it goes to, or the picker when that is not settled. */
export function DraftTo({
  draft,
  candidates,
  chosen,
  onChoose,
  fieldId,
  disabled,
  forcePicker = false,
}: DraftToProps) {
  const recipient = draft.recipient
  const unresolved = needsRecipient(draft) || (forcePicker && !!onChoose)

  let value: ReactNode
  if (!unresolved && recipient) {
    value = (
      <Tooltip>
        <TooltipTrigger asChild>
          <span className="block truncate text-sm font-medium">
            {recipientName(recipient)}
          </span>
        </TooltipTrigger>
        <TooltipContent side="top" className="max-w-sm break-words text-xs">
          {recipient.email}
        </TooltipContent>
      </Tooltip>
    )
  } else if (!onChoose) {
    value = (
      <span className="block truncate text-sm font-medium">
        {chosen?.label || draft.to || "Nobody chosen"}
      </span>
    )
  } else {
    value = (
      <div className="space-y-1.5">
        {needsRecipient(draft) && (
          <p className="text-xs break-words text-muted-foreground">
            {draft.recipient_state === "ambiguous"
              ? `Several people match “${draft.to}”. Choose one.`
              : `Nobody matches “${draft.to}”. Choose a person.`}
          </p>
        )}
        <UserSelectField
          id={fieldId}
          value={chosen}
          onChange={onChoose}
          placeholder="Choose a person"
          suggestions={candidates}
          disabled={disabled}
        />
      </div>
    )
  }

  return (
    <div className="min-w-0 space-y-0.5">
      <p className="text-xs text-muted-foreground">To</p>
      {value}
    </div>
  )
}

/** Block 3 — the summary, as written. */
export function DraftSummary({
  summary,
  clamp,
}: {
  summary: string
  /** The card clamps it to four lines; the dialog shows it whole. */
  clamp?: boolean
}) {
  if (!summary.trim()) return null
  return (
    <p
      className={cn(
        "text-sm break-words whitespace-pre-wrap",
        clamp && "line-clamp-4",
      )}
    >
      {summary}
    </p>
  )
}

/** Blocks 4 and 5 — the files, then the body through the recipient's renderer. */
export function DraftFilesAndBody({
  draft,
  body,
}: {
  draft: UserMessageDraftListItem
  /** Unknown until the draft's detail has loaded. */
  body: string | undefined
}) {
  const files = draft.files ?? []
  return (
    <div className="min-w-0 space-y-3">
      <MessageFiles
        files={files}
        download={filesRouteDownload(`/api/v1/messages/drafts/${draft.id}`)}
      />
      {body === undefined
        ? null
        : body.trim() && (
            <MessageMarkdown
              content={body}
              className="prose prose-sm max-w-none break-words dark:prose-invert [&_p]:whitespace-pre-line"
            />
          )}
    </div>
  )
}
