import { useQueryClient } from "@tanstack/react-query"
import { Check, ListChecks, X } from "lucide-react"
import { useEffect, useMemo, useRef, useState } from "react"

import type { MessagePublic } from "@/client"
import { Button } from "@/components/ui/button"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { useAgentPluginNeeds } from "@/hooks/useAgentPluginNeeds"
import useCustomToast from "@/hooks/useCustomToast"
import {
  accessFingerprint,
  asksForSetup,
  CONTINUE_MESSAGE,
  onlyAccessLeft,
  pluginNeedsQueryKey,
  setupSentence,
  signInFailed,
  unfinishedPlugins,
} from "@/utils/pluginNeeds"
import { FinishSetupDialog } from "./FinishSetupDialog"

function readHidden(key: string): string | null {
  try {
    return localStorage.getItem(key)
  } catch {
    return null
  }
}

function writeHidden(key: string, value: string) {
  try {
    localStorage.setItem(key, value)
  } catch {
    // Hidden until the next reload, then.
  }
}

/** Glyph-only, at the end of the strip. */
function StripClose({
  label,
  onClick,
}: {
  label: string
  onClick: () => void
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="h-7 w-7 shrink-0"
          aria-label={label}
          onClick={onClick}
        >
          <X className="h-3.5 w-3.5" />
        </Button>
      </TooltipTrigger>
      <TooltipContent side="top" className="text-xs">
        {label}
      </TooltipContent>
    </Tooltip>
  )
}

const STRIP = "flex items-center gap-2 border-t bg-muted/50 px-4 py-2 text-sm"

interface FinishSetupStripProps {
  agentId: string
  /** The session's last message. */
  lastMessage: MessagePublic | undefined
  isStreaming: boolean
  /** Send a message to the agent. */
  onSend: (content: string) => Promise<void>
  /** Where focus goes when the strip's own control goes away. */
  focusInput: () => void
}

/**
 * S1: one line above the chat input while a plugin of the user's agent can't
 * work yet, and, when the agent stopped to wait for that, the way to send it
 * on. It goes when the needs do; only a strip that waits for somebody else's
 * approval on GitHub can be hidden. Loading and errors render nothing.
 */
export function FinishSetupStrip({
  agentId,
  lastMessage,
  isStreaming,
  onSend,
  focusInput,
}: FinishSetupStripProps) {
  const queryClient = useQueryClient()
  const { showSuccessToast } = useCustomToast()
  const {
    needs: anyNeeds,
    query,
    isOwner,
    userId,
  } = useAgentPluginNeeds(agentId)
  const needs = isOwner ? anyNeeds : undefined
  const unfinished = useMemo(() => unfinishedPlugins(needs), [needs])

  const [open, setOpen] = useState(false)
  // A failed MCP sign-in doesn't hold the strip, but the open dialog keeps
  // that plugin so `Try again` stays reachable; `Done` closes it.
  const dialogPlugins = useMemo(
    () =>
      (needs?.plugins ?? []).filter(
        (plugin) => !plugin.ready || (open && signInFailed(plugin)),
      ),
    [needs, open],
  )
  const [sending, setSending] = useState(false)
  const [dismissedId, setDismissedId] = useState<string | null>(null)
  const [hiddenNow, setHiddenNow] = useState<string | null>(null)

  // A turn may end because something was refused: read the needs again, and
  // don't offer Continue on the old answer.
  const [wasStreaming, setWasStreaming] = useState(isStreaming)
  const [turnEndedAt, setTurnEndedAt] = useState(0)
  if (wasStreaming !== isStreaming) {
    setWasStreaming(isStreaming)
    if (!isStreaming) setTurnEndedAt(Date.now())
  }
  useEffect(() => {
    if (turnEndedAt === 0) return
    void queryClient.invalidateQueries({
      queryKey: pluginNeedsQueryKey(agentId),
    })
  }, [turnEndedAt, agentId, queryClient])

  // A plugin whose only step was a credential leaves the list once fixed, so
  // "nothing left" after having seen a step is also a finished setup.
  const [sawUnfinished, setSawUnfinished] = useState(false)
  if (unfinished.length > 0 && !sawUnfinished) setSawUnfinished(true)

  const waiting = !isStreaming && asksForSetup(lastMessage)
  const canContinue =
    waiting &&
    query.isFetchedAfterMount &&
    query.dataUpdatedAt >= turnEndedAt &&
    !!needs &&
    !needs.plugins.some(signInFailed) &&
    (needs.plugins.length > 0 || sawUnfinished) &&
    unfinished.length === 0 &&
    !needs.github.closed_at

  // While the dialog is open, a plugin that leaves the list is ready: say so,
  // and close once none is left. The toast helper is a new function every
  // render, so the effect reads it through a ref and runs on data only.
  const toastReady = useRef(showSuccessToast)
  toastReady.current = showSuccessToast
  // Continue says it already.
  const quiet = useRef(canContinue)
  quiet.current = canContinue
  const previous = useRef<Map<string, string>>(new Map())
  useEffect(() => {
    if (!needs) return
    const current = new Map(
      dialogPlugins.map((plugin) => [plugin.link_id, plugin.title]),
    )
    if (open) {
      for (const [id, title] of previous.current) {
        if (!current.has(id) && !quiet.current) {
          toastReady.current(`${title} is ready`)
        }
      }
      if (current.size === 0) setOpen(false)
    }
    previous.current = current
  }, [needs, dialogPlugins, open])

  const accessOnly = onlyAccessLeft(unfinished)
  const hiddenKey = `finish-setup-hidden:${userId}:${agentId}`
  const fingerprint = accessOnly ? accessFingerprint(unfinished) : ""
  const hidden =
    accessOnly &&
    !waiting &&
    (hiddenNow ?? readHidden(hiddenKey)) === fingerprint

  const hide = () => {
    writeHidden(hiddenKey, fingerprint)
    setHiddenNow(fingerprint)
    focusInput()
  }

  const goOn = async () => {
    setSending(true)
    focusInput()
    await onSend(CONTINUE_MESSAGE)
    setSending(false)
  }

  return (
    <>
      {unfinished.length > 0 && !hidden && (
        <div className={STRIP}>
          <ListChecks className="h-4 w-4 shrink-0 text-warning" />
          <span className="line-clamp-2 min-w-0 flex-1 sm:line-clamp-1">
            {setupSentence(unfinished)}
          </span>
          <Button
            size="sm"
            variant="outline"
            className="shrink-0"
            onClick={() => setOpen(true)}
          >
            Finish setup
          </Button>
          {accessOnly && !waiting && (
            <StripClose label="Hide until something changes" onClick={hide} />
          )}
        </div>
      )}
      {canContinue && lastMessage?.id !== dismissedId && (
        <div className={STRIP}>
          <Check className="h-4 w-4 shrink-0 text-success" />
          <span className="min-w-0 flex-1">Setup is finished.</span>
          <Button
            size="sm"
            variant="outline"
            className="shrink-0"
            disabled={sending}
            onClick={() => void goOn()}
          >
            Continue
          </Button>
          <StripClose
            label="Dismiss"
            onClick={() => {
              setDismissedId(lastMessage?.id ?? null)
              focusInput()
            }}
          />
        </div>
      )}
      <FinishSetupDialog
        agentId={agentId}
        needs={needs}
        plugins={dialogPlugins}
        open={open}
        onOpenChange={setOpen}
        onCloseAutoFocus={(event) => {
          // The dialog closed itself and took the strip's button with it.
          if (unfinished.length === 0) {
            event.preventDefault()
            focusInput()
          }
        }}
      />
    </>
  )
}
