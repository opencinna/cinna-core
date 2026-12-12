import { useNavigate } from "@tanstack/react-router"
import { CircleSlash, Loader2, MessageSquare } from "lucide-react"

import type { UserMessageDraftListItem } from "@/client"
import { RowActionsMenu } from "@/components/Common/RowActionsMenu"
import {
  DropdownMenuItem,
  DropdownMenuSeparator,
} from "@/components/ui/dropdown-menu"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import useCustomToast from "@/hooks/useCustomToast"
import { PLAIN_SESSION_SEARCH } from "@/utils/sessionLink"
import { draftTitle } from "./MessageDraftContent"
import {
  DRAFT_PENDING_LABEL,
  draftErrorCopy,
  useDraftAction,
  usePendingDraftAction,
} from "./messageDraftQueries"

/** The `⋯` of a row in "To approve": Open the chat · Decline. */
export function DraftRowMenu({ draft }: { draft: UserMessageDraftListItem }) {
  const navigate = useNavigate()
  const { showSuccessToast, showErrorToast } = useCustomToast()
  const pending = usePendingDraftAction(draft.id)
  const action = useDraftAction(draft.id)

  if (pending) {
    const label = DRAFT_PENDING_LABEL[pending]
    return (
      <Tooltip>
        <TooltipTrigger asChild>
          <span
            className="flex h-7 w-7 items-center justify-center"
            aria-live="polite"
          >
            <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" />
            <span className="sr-only">{label}</span>
          </span>
        </TooltipTrigger>
        <TooltipContent side="top" className="text-xs">
          {label}
        </TooltipContent>
      </Tooltip>
    )
  }

  const sessionId = draft.session_id
  return (
    <RowActionsMenu label={`the message ${draftTitle(draft)}`}>
      {sessionId && (
        <>
          <DropdownMenuItem
            onSelect={() =>
              void navigate({
                to: "/session/$sessionId",
                params: { sessionId },
                search: PLAIN_SESSION_SEARCH,
              })
            }
          >
            <MessageSquare />
            Open the chat
          </DropdownMenuItem>
          <DropdownMenuSeparator />
        </>
      )}
      <DropdownMenuItem
        onSelect={() =>
          action.mutate(
            { kind: "decline" },
            {
              onSuccess: () => showSuccessToast("Message declined"),
              onError: (error) =>
                showErrorToast(draftErrorCopy(error, "decline").text),
            },
          )
        }
      >
        <CircleSlash />
        Decline
      </DropdownMenuItem>
    </RowActionsMenu>
  )
}
