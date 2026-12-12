import { Lightbulb } from "lucide-react"
import { ToolCallBlock } from "./ToolCallBlock"
import { MarkdownRenderer } from "./MarkdownRenderer"
import { WebappActionBlock } from "./WebappActionBlock"
import { AttachmentBlock } from "./AttachmentBlock"
import type { StreamEvent } from "@/hooks/useSessionStreaming"
import { isCapabilityProposeTool } from "@/utils/capabilities"
import { isMessagesSendTool } from "@/utils/messageDrafts"

interface StreamEventRendererProps {
  events: StreamEvent[]
  conversationModeUi?: string
  /** `false` while the text is still streaming: component references stay plain text. */
  refCards?: boolean
  /** The persisted message these events belong to; unknown while live. */
  messageId?: string
  /** The message is still streaming. */
  isLive?: boolean
}

/**
 * For each `capabilities_propose` event, its position among the message's
 * proposals of the same `ref` (plan §3.4: the k-th proposal of that ref).
 */
function proposalOccurrences(events: StreamEvent[]): Map<number, number> {
  const seen = new Map<string, number>()
  const byIndex = new Map<number, number>()
  events.forEach((event, idx) => {
    if (event.type !== "tool" || !isCapabilityProposeTool(event.tool_name)) return
    const ref = String(event.metadata?.tool_input?.ref ?? "")
    const k = seen.get(ref) ?? 0
    seen.set(ref, k + 1)
    byIndex.set(idx, k)
  })
  return byIndex
}

/**
 * The message's `messages_send` calls (plan §3.4): each call's position, and
 * the input titles of all of them, which the draft match walks in order.
 */
function draftCalls(events: StreamEvent[]) {
  const titles: (string | undefined)[] = []
  const positions = new Map<number, number>()
  events.forEach((event, idx) => {
    if (event.type !== "tool" || !isMessagesSendTool(event.tool_name)) return
    const title = event.metadata?.tool_input?.title
    positions.set(idx, titles.length)
    titles.push(typeof title === "string" ? title : undefined)
  })
  return { titles, positions }
}

export function StreamEventRenderer({ events, conversationModeUi = "detailed", refCards = true, messageId, isLive = false }: StreamEventRendererProps) {
  if (!events || events.length === 0) {
    return null
  }
  const occurrences = proposalOccurrences(events)
  const drafts = draftCalls(events)

  return (
    <div className="space-y-3">
      {events.map((event, idx) => {
        const key = event.event_seq ?? idx
        if (event.type === "tool") {
          // Render tool call with structured fields
          return (
            <ToolCallBlock
              key={key}
              toolName={event.tool_name || "Unknown Tool"}
              toolInput={event.metadata?.tool_input}
              conversationModeUi={conversationModeUi}
              messageId={messageId}
              occurrence={occurrences.get(idx)}
              isLive={isLive}
              draftCall={
                drafts.positions.has(idx)
                  ? { position: drafts.positions.get(idx) ?? 0, titles: drafts.titles }
                  : undefined
              }
            />
          )
        } else if (event.type === "assistant" && event.content.trim()) {
          // Render assistant text with markdown support
          return (
            <MarkdownRenderer
              key={key}
              content={event.content}
              refCards={refCards}
              className="prose dark:prose-invert max-w-none prose-p:leading-normal prose-p:my-2 prose-ul:my-2 prose-li:my-0"
            />
          )
        } else if (event.type === "thinking" && conversationModeUi !== "compact") {
          // Render thinking block - strip [Thinking] prefix if present (hidden in compact mode)
          const thinkingContent = event.content.replace(/^\[Thinking\]\s*/i, "").trim()
          if (!thinkingContent) {
            return null
          }
          return (
            <div key={key} className="flex items-start gap-2 text-xs text-muted-foreground bg-muted/50 rounded px-3 py-2">
              <Lightbulb className="h-3.5 w-3.5 mt-0.5 shrink-0" />
              <MarkdownRenderer
                content={thinkingContent}
                className="prose dark:prose-invert max-w-none text-xs prose-p:text-xs prose-p:leading-tight prose-p:my-0.5 prose-ul:my-0.5 prose-ul:text-xs prose-li:my-0 prose-li:leading-tight prose-headings:text-xs prose-headings:my-1 prose-code:text-xs"
              />
            </div>
          )
        } else if (event.type === "webapp_action") {
          return (
            <WebappActionBlock
              key={key}
              action={event.content}
              data={event.metadata?.data}
              isCompact={conversationModeUi === "compact"}
            />
          )
        } else if (event.type === "attachment") {
          return (
            <AttachmentBlock
              key={key}
              variant="attachment"
              fileId={event.metadata?.file_id}
              filename={event.metadata?.filename}
              mimeType={event.metadata?.mime_type}
              size={event.metadata?.size}
              isCompact={conversationModeUi === "compact"}
            />
          )
        } else if (event.type === "attachment_error") {
          return (
            <AttachmentBlock
              key={key}
              variant="attachment_error"
              errorReason={event.content}
            />
          )
        } else if (event.type === "system" && event.content.trim()) {
          // Render system notification (e.g., interrupt notifications)
          const isInterruptNotification = event.metadata?.interrupt_notification
          return (
            <div
              key={key}
              className={`text-sm px-3 py-2 rounded ${
                isInterruptNotification
                  ? "bg-yellow-100 dark:bg-yellow-900/30 text-yellow-800 dark:text-yellow-200 border border-yellow-200 dark:border-yellow-800/30"
                  : "bg-muted text-muted-foreground"
              }`}
            >
              {event.content}
            </div>
          )
        } else if (event.type === "tool_result_delta" && event.content) {
          // Render command output chunk (stdout=default, stderr=amber)
          const isStderr = event.metadata?.stream === "stderr"
          return (
            <pre
              key={key}
              className={`text-xs font-mono whitespace-pre-wrap break-all px-2 py-0.5 ${
                isStderr
                  ? "text-amber-600 dark:text-amber-400"
                  : "text-foreground"
              }`}
            >
              {event.content}
            </pre>
          )
        }
        return null
      })}
    </div>
  )
}
