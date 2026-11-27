import { useMemo } from "react"

import type { AgentDetailsPublic } from "@/client"

import { AgentDetailsMarkdown } from "./AgentDetailsMarkdown"
import { neutraliseFrameLinks } from "./frameLinks"

/** Which of the two documents the reader picked (S4). */
export type AgentDetailsShown = "custom" | "generated"

interface AgentDetailsViewProps {
  details: AgentDetailsPublic
  shown: AgentDetailsShown
  size: "card" | "expanded"
  subjectName: string
}

/**
 * Exactly the sandbox contract C5 names for the web: popups may open (links
 * with `target="_blank"`) and escape the sandbox, nothing else. No
 * `allow-scripts`, no `allow-same-origin`: the publisher's page can neither
 * run code nor reach this origin's storage, cookies or DOM.
 */
const DETAILS_FRAME_SANDBOX = "allow-popups allow-popups-to-escape-sandbox"

/**
 * The expanded pane is 70vh, but never taller than what the dialog
 * (`max-h-[85vh]`) leaves under its header and the source switch, so on a
 * short window the frame's bottom edge is not clipped.
 */
const EXPANDED_HEIGHT = "h-[min(70vh,calc(85vh-12rem))]"

/**
 * The document pane (S6): a fixed-height sandboxed frame for an HTML page, or
 * the boundary markdown renderer for markdown (every platform summary, and a
 * custom `.md`). The pane scrolls; the card or dialog around it never grows.
 */
export function AgentDetailsView({
  details,
  shown,
  size,
  subjectName,
}: AgentDetailsViewProps) {
  const expanded = size === "expanded"
  const showGenerated = shown === "generated" || details.source === "generated"
  const isFrame = !showGenerated && details.format === "html"
  // C5: no in-frame navigation after the initial load (see frameLinks.ts).
  const frameDoc = useMemo(
    () => (isFrame ? neutraliseFrameLinks(details.content) : ""),
    [isFrame, details.content],
  )

  if (isFrame) {
    return (
      <div
        className={`${expanded ? EXPANDED_HEIGHT : "h-[420px]"} overflow-hidden rounded-md border`}
      >
        <iframe
          srcDoc={frameDoc}
          sandbox={DETAILS_FRAME_SANDBOX}
          referrerPolicy="no-referrer"
          title={`Details of ${subjectName}`}
          // A page with no background of its own is transparent in a frame,
          // so on the dark skin its default black text sits on the dark card.
          // White is the canvas the same page gets in a browser tab; the
          // document's own background still paints over it.
          className="block h-full w-full bg-white"
        />
      </div>
    )
  }

  const content = showGenerated ? details.generated.content : details.content
  return (
    <div
      className={`${expanded ? EXPANDED_HEIGHT : "max-h-[420px]"} overflow-y-auto rounded-md border p-4 pr-6`}
    >
      <AgentDetailsMarkdown
        content={content}
        className="prose prose-sm dark:prose-invert max-w-none break-words"
      />
    </div>
  )
}
