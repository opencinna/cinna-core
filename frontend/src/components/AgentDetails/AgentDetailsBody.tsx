import type { ReactNode } from "react"

import type { AgentDetailsPublic } from "@/client"
import {
  SEGMENTED_LIST_CLASS,
  SEGMENTED_PANEL_FOCUS_CLASS,
  SEGMENTED_TRIGGER_CLASS,
} from "@/components/Common/SegmentedTabs"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"

import { type AgentDetailsShown, AgentDetailsView } from "./AgentDetailsView"

interface AgentDetailsBodyProps {
  details: AgentDetailsPublic
  shown: AgentDetailsShown
  onShownChange: (shown: AgentDetailsShown) => void
  size: "card" | "expanded"
  subjectName: string
  /** Rendered at the right end of the source-switch row (custom pages only). */
  switchTrailing?: ReactNode
}

/**
 * The source switch (S4) over the document pane (S6). The switch exists only
 * when the publisher wrote a page (`source === "custom"`); with a generated
 * summary there is one document and nothing to pick, so nothing renders but
 * the pane. Same two labels on every host and in the Expand dialog. A
 * segmented control, not a `Switch`: it picks which of two documents is shown,
 * it does not save a setting.
 */
export function AgentDetailsBody({
  details,
  shown,
  onShownChange,
  size,
  subjectName,
  switchTrailing,
}: AgentDetailsBodyProps) {
  if (details.source !== "custom") {
    return (
      <AgentDetailsView
        details={details}
        shown="generated"
        size={size}
        subjectName={subjectName}
      />
    )
  }

  const panelClass = `mt-0 min-w-0 ${SEGMENTED_PANEL_FOCUS_CLASS}`
  return (
    <Tabs
      value={shown}
      onValueChange={(value) => onShownChange(value as AgentDetailsShown)}
      className="min-w-0 gap-3"
    >
      <div className="flex items-center justify-between gap-2">
        <TabsList className={SEGMENTED_LIST_CLASS}>
          <TabsTrigger value="custom" className={SEGMENTED_TRIGGER_CLASS}>
            Publisher's page
          </TabsTrigger>
          <TabsTrigger value="generated" className={SEGMENTED_TRIGGER_CLASS}>
            Platform summary
          </TabsTrigger>
        </TabsList>
        {switchTrailing}
      </div>
      <TabsContent value="custom" className={panelClass}>
        <AgentDetailsView
          details={details}
          shown="custom"
          size={size}
          subjectName={subjectName}
        />
      </TabsContent>
      <TabsContent value="generated" className={panelClass}>
        <AgentDetailsView
          details={details}
          shown="generated"
          size={size}
          subjectName={subjectName}
        />
      </TabsContent>
    </Tabs>
  )
}
