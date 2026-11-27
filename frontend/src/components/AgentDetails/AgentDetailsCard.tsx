import { AlertTriangle, BookOpen, Maximize2, RefreshCw } from "lucide-react"
import { type ReactNode, useState } from "react"

import type { AgentDetailsPublic } from "@/client"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Skeleton } from "@/components/ui/skeleton"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"

import { AgentDetailsBody } from "./AgentDetailsBody"
import { AgentDetailsExpandDialog } from "./AgentDetailsExpandDialog"
import type { AgentDetailsShown } from "./AgentDetailsView"

type DetailsWarning = AgentDetailsPublic["warnings"][number]

const WARNING_COPY: Record<DetailsWarning, string> = {
  both_present:
    "Both docs/AGENT_DETAILS.html and docs/AGENT_DETAILS.md exist; only one is shown, HTML first.",
  too_large: "A Details file is over 1 MiB and is not shown.",
  invalid_encoding: "A Details file is not UTF-8 text and is not shown.",
}

interface AgentDetailsCardProps {
  /** `null` is the endpoint's 404 — nothing to show, the card is not rendered. */
  details: AgentDetailsPublic | null | undefined
  isLoading: boolean
  error: unknown
  onRetry: () => void
  /** The agent's name, for the frame's title and the Expand dialog. */
  subjectName: string
  /** Defaults to "Details". */
  title?: string
  /**
   * A fixed sentence for the header. Without one the header says whose
   * document is on screen, which changes with the source switch.
   */
  description?: string
  /** The owner's preview lists Details-file problems above the pane. */
  showWarnings?: boolean
  refresh?: { onRefresh: () => void; isRefreshing: boolean }
  /**
   * "plain" drops the card chrome and header: the document sits directly on
   * the page, with only an Expand button (at the end of the source switch
   * row when there is one). Ignores `title`, `description`, `showWarnings`
   * and `refresh`. Default "card".
   */
  variant?: "card" | "plain"
}

function HeaderIconButton({
  label,
  onClick,
  disabled,
  children,
}: {
  label: string
  onClick: () => void
  disabled?: boolean
  children: ReactNode
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        {/* A disabled button gets no pointer events; the span keeps the
            tooltip reachable while a refresh runs. */}
        <span>
          <Button
            variant="ghost"
            size="icon"
            className="h-7 w-7"
            onClick={onClick}
            disabled={disabled}
            aria-label={label}
          >
            {children}
          </Button>
        </span>
      </TooltipTrigger>
      <TooltipContent side="top" className="text-xs">
        {label}
      </TooltipContent>
    </Tooltip>
  )
}

/**
 * An agent's Details as a card with a fixed-height document pane (S1–S3): the
 * install page, the desktop agent page and the owner's Bundle-tab preview.
 * The pane never grows the card; Expand opens the same document in a dialog.
 * The card owns the source segment so the dialog opens on what the card shows.
 */
export function AgentDetailsCard({
  details,
  isLoading,
  error,
  onRetry,
  subjectName,
  title = "Details",
  description,
  showWarnings = false,
  refresh,
  variant = "card",
}: AgentDetailsCardProps) {
  const [shown, setShown] = useState<AgentDetailsShown>("custom")
  const [expanded, setExpanded] = useState(false)

  // 404: the reader may not see Details for this subject, or there are none.
  if (details === null) return null

  const showsPublisherPage = details?.source === "custom" && shown === "custom"
  const headerDescription =
    description ||
    (showsPublisherPage
      ? "Written by the publisher."
      : "Generated from the agent's settings.")
  const warnings = showWarnings
    ? Array.from(new Set(details?.warnings ?? []))
    : []

  const dialog = details && (
    <AgentDetailsExpandDialog
      open={expanded}
      onOpenChange={setExpanded}
      details={details}
      shown={shown}
      onShownChange={setShown}
      subjectName={subjectName}
    />
  )

  const expandButton = (
    <HeaderIconButton label="Expand" onClick={() => setExpanded(true)}>
      <Maximize2 className="h-3.5 w-3.5" />
    </HeaderIconButton>
  )

  if (variant === "plain") {
    return (
      <div className="space-y-3">
        {details ? (
          <>
            {details.source !== "custom" && (
              <div className="flex justify-end">{expandButton}</div>
            )}
            <AgentDetailsBody
              switchTrailing={expandButton}
              details={details}
              shown={shown}
              onShownChange={setShown}
              size="card"
              subjectName={subjectName}
            />
          </>
        ) : error && !isLoading ? (
          <QueryErrorAlert
            error={error}
            fallback="Couldn't load the details"
            onRetry={onRetry}
          />
        ) : (
          <Skeleton className="h-[420px] w-full rounded-md" />
        )}
        {dialog}
      </div>
    )
  }

  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="flex items-center gap-2 min-w-0">
          <BookOpen className="h-5 w-5 shrink-0" />
          <span className="truncate">{title}</span>
          <div className="ml-auto flex shrink-0 items-center gap-1">
            {refresh && (
              <HeaderIconButton
                label={refresh.isRefreshing ? "Refreshing…" : "Refresh"}
                onClick={refresh.onRefresh}
                disabled={refresh.isRefreshing}
              >
                <RefreshCw
                  className={`h-3.5 w-3.5 ${refresh.isRefreshing ? "animate-spin" : ""}`}
                />
              </HeaderIconButton>
            )}
            {details && (
              <HeaderIconButton
                label="Expand"
                onClick={() => setExpanded(true)}
              >
                <Maximize2 className="h-3.5 w-3.5" />
              </HeaderIconButton>
            )}
          </div>
        </CardTitle>
        <CardDescription>{headerDescription}</CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        {warnings.length > 0 && (
          <Alert className="border-warning text-warning">
            <AlertTriangle />
            <AlertTitle>Check your Details file</AlertTitle>
            <AlertDescription>
              <ul className="list-disc space-y-0.5 pl-4 text-xs">
                {warnings.map((code) => (
                  <li key={code}>{WARNING_COPY[code] || code}</li>
                ))}
              </ul>
            </AlertDescription>
          </Alert>
        )}
        {details ? (
          <AgentDetailsBody
            details={details}
            shown={shown}
            onShownChange={setShown}
            size="card"
            subjectName={subjectName}
          />
        ) : error && !isLoading ? (
          <QueryErrorAlert
            error={error}
            fallback="Couldn't load the details"
            onRetry={onRetry}
          />
        ) : (
          <Skeleton className="h-[420px] w-full rounded-md" />
        )}
      </CardContent>
      {dialog}
    </Card>
  )
}
