import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { useNavigate } from "@tanstack/react-router"
import { useEffect, useMemo, useState } from "react"

import {
  ApiError,
  SessionsService,
  type UserMessagePublic,
  UserMessagesService,
} from "@/client"
import { AgentSelectorList } from "@/components/Common/AgentSelectorDialog"
import { SearchableSelect } from "@/components/Common/SearchableSelect"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Label } from "@/components/ui/label"
import { LoadingButton } from "@/components/ui/loading-button"
import useAuth from "@/hooks/useAuth"
import { leaveComposerHandoff, PLAIN_SESSION_SEARCH } from "@/utils/sessionLink"
import { ActionErrorAlert } from "./ActionErrorAlert"
import { handOffErrorText } from "./handOffErrors"
import { invalidateUserMessages } from "./messageQueries"

const NEW_CHAT = "new"
const CHATS_SHOWN = 20

/** The user's own conversation chats with one agent, newest first. */
function useAgentChats(agentId: string, userId: string | undefined) {
  return useQuery({
    queryKey: ["open-with-agent-chats", agentId],
    queryFn: () =>
      SessionsService.listSessions({
        agentId,
        limit: 50,
        orderBy: "last_message_at",
        orderDesc: true,
      }),
    enabled: !!agentId && !!userId,
    select: (data) =>
      data.data.filter(
        (s) =>
          s.user_id === userId &&
          !s.guest_share_id &&
          s.mode === "conversation",
      ),
  })
}

interface OpenWithAgentDialogProps {
  message: UserMessagePublic
  onClose: () => void
}

/**
 * S10 — puts a received message in a chat with one of the user's agents, as
 * `message.md` and its files in the composer. Nothing is sent from here.
 * Mount it only while open.
 */
export function OpenWithAgentDialog({
  message,
  onClose,
}: OpenWithAgentDialogProps) {
  const { user } = useAuth()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const [agentId, setAgentId] = useState("")
  const [chatId, setChatId] = useState(NEW_CHAT)
  const [errorText, setErrorText] = useState<string | null>(null)

  // A reply to a message sent from one of the user's chats opens there by default.
  const originId = message.reply_to_origin_session_id || undefined
  const origin = useQuery({
    queryKey: ["open-with-agent-origin", originId],
    queryFn: () => SessionsService.getSession({ id: originId ?? "" }),
    enabled: !!originId,
    retry: false,
  })
  const originChat =
    origin.data?.agent_id && origin.data.mode === "conversation"
      ? origin.data
      : undefined
  const [preselected, setPreselected] = useState(false)
  useEffect(() => {
    if (!originChat?.agent_id || preselected) return
    setPreselected(true)
    setAgentId(originChat.agent_id)
    setChatId(originChat.id)
  }, [originChat, preselected])

  const chats = useAgentChats(agentId, user?.id)
  // "New chat" alone is not the whole list: nothing to pick until it loads.
  const chatsLoading = !!agentId && chats.isLoading
  const options = useMemo(() => {
    const list = (chats.data ?? []).slice(0, CHATS_SHOWN)
    if (originChat && originChat.agent_id === agentId) {
      if (!list.some((s) => s.id === originChat.id)) list.unshift(originChat)
    }
    return [
      { value: NEW_CHAT, label: "New chat" },
      ...list.map((s) => ({ value: s.id, label: s.title || "Untitled chat" })),
    ]
  }, [chats.data, originChat, agentId])

  const open = useMutation({
    mutationFn: () =>
      UserMessagesService.openUserMessage({
        messageId: message.id,
        requestBody: {
          agent_id: agentId,
          session_id: chatId === NEW_CHAT ? null : chatId,
        },
      }),
    onSuccess: (opened) => {
      leaveComposerHandoff(opened.session_id, {
        text: opened.prefill,
        files: opened.files,
      })
      void invalidateUserMessages(queryClient)
      onClose()
      void navigate({
        to: "/session/$sessionId",
        params: { sessionId: opened.session_id },
        search: PLAIN_SESSION_SEARCH,
      })
    },
    onError: (error) => {
      setErrorText(handOffErrorText(error, "open"))
      const code =
        error instanceof ApiError
          ? (error.body as { detail?: unknown } | undefined)?.detail
          : undefined
      if (code === "session_not_usable") {
        setChatId(NEW_CHAT)
        void chats.refetch()
      } else if (code === "agent_not_found") {
        setAgentId("")
        setChatId(NEW_CHAT)
      }
    },
  })

  const showOriginHint =
    !!originChat && agentId === originChat.agent_id && chatId === originChat.id

  return (
    <Dialog open onOpenChange={(next) => !next && !open.isPending && onClose()}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>Open with an agent</DialogTitle>
          <DialogDescription>
            The agent gets the message and its files in a chat. Nothing is sent
            until you send it.
          </DialogDescription>
        </DialogHeader>

        <div className="min-w-0 space-y-4">
          <div className="space-y-2">
            <Label>Agent</Label>
            <AgentSelectorList
              mode="single"
              selectedAgentId={agentId || null}
              onSelect={(id) => {
                setAgentId(id)
                setChatId(NEW_CHAT)
                setErrorText(null)
              }}
              placeholder="Choose an agent"
              disabled={open.isPending}
            />
          </div>
          <div className="space-y-2">
            <Label>Chat</Label>
            <SearchableSelect
              value={chatId}
              onChange={(value) => {
                setChatId(value)
                setErrorText(null)
              }}
              options={chatsLoading ? [] : options}
              searchPlaceholder="Search chats..."
              emptyText="No chats match."
              className="w-full"
              placeholder="Loading chats…"
              disabled={!agentId || open.isPending || chatsLoading}
            />
            {chats.isError && (
              <p className="text-xs text-muted-foreground">
                Couldn't load this agent's chats.
              </p>
            )}
            {showOriginHint && (
              <p className="text-xs text-muted-foreground">
                This is the chat your message came from.
              </p>
            )}
          </div>
          {errorText && <ActionErrorAlert text={errorText} />}
        </div>

        <DialogFooter>
          <Button variant="ghost" disabled={open.isPending} onClick={onClose}>
            Cancel
          </Button>
          <LoadingButton
            loading={open.isPending}
            disabled={!agentId || chatsLoading}
            onClick={() => {
              setErrorText(null)
              open.mutate()
            }}
          >
            {open.isPending ? "Opening…" : "Open"}
          </LoadingButton>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
