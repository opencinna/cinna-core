import { useMemo } from "react"

import type { AgentDetailsPublic } from "@/client"

import { useTheme } from "@/components/theme-provider"

import { AgentDetailsMarkdown } from "./AgentDetailsMarkdown"
import { frameDocument } from "./frameTheme"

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
  const { resolvedTheme } = useTheme()
  // C5: no in-frame navigation after the initial load (see frameLinks.ts).
  // C6: the page follows the app's theme (see frameTheme.ts); a theme change
  // makes a new srcDoc, so the frame renders again.
  const frame = useMemo(
    () => (isFrame ? frameDocument(details.content, resolvedTheme) : null),
    [isFrame, details.content, resolvedTheme],
  )

  if (frame) {
    const darkCanvas = frame.scheme === "dark"
    return (
      <div
        className={`${expanded ? EXPANDED_HEIGHT : "h-[420px]"} overflow-hidden rounded-md border`}
      >
        <iframe
          srcDoc={frame.doc}
          sandbox={DETAILS_FRAME_SANDBOX}
          referrerPolicy="no-referrer"
          title={`Details of ${subjectName}`}
          // A page with no background of its own is transparent in a frame.
          // The canvas follows the scheme the page renders in (C6 step 5):
          // white for a light page, the way a browser tab shows it, so a page
          // with no dark styles keeps its dark text readable in a dark app;
          // the app's dark page surface (`bg-background`) for a dark-capable
          // page in a dark app. The document's own background paints over it.
          // The frame's `color-scheme` must equal the page's: where the two
          // differ, Chromium paints an opaque canvas of its own over this
          // background (the app sets no `color-scheme`, so it would be
          // `normal`, and a dark page would show #121212, not the token).
          className={`block h-full w-full ${darkCanvas ? "bg-background [color-scheme:dark]" : "bg-white [color-scheme:light]"}`}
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
