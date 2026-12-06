import {
  BadgeCheck,
  ChevronDown,
  PackageSearch,
  TerminalSquare,
} from "lucide-react"
import { Fragment, type ReactNode } from "react"

import type { CapabilityItem, CapabilityProposalPublic } from "@/client"
import { RowInfo } from "@/components/Common/ListRow"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { cn } from "@/lib/utils"
import {
  ADD_ICON,
  ADD_WORD,
  agentSubKind,
  type CardVariant,
  KIND_ICON,
  KIND_WORD,
  trustGlyph,
  VARIANT_TITLE,
} from "@/utils/capabilities"

const CONTENTS_SHOWN = 3

function versionLabel(version: string): string {
  return /^\d/.test(version) ? `v${version}` : version
}

function shortDigest(digest: string): string {
  return digest.replace(/^sha256:/, "").slice(0, 12)
}

/**
 * The header title. On knowledge and agent cards with a `web_url` it is the
 * Open link ("View in catalog" for a catalog agent): plain text, new tab, no
 * API call — `open` is never a button (UI spec S1).
 */
function HeaderTitle({
  title,
  href,
}: {
  title: string
  href: string | null | undefined
}) {
  if (!href) {
    return <span className="min-w-0 truncate font-medium">{title}</span>
  }
  return (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      aria-label={`${title}, opens in a new tab`}
      className="min-w-0 truncate font-medium hover:underline"
    >
      {title}
    </a>
  )
}

/** Block 1: kind glyph, title, version, the identity facts behind `Info`. */
export function CapabilityCardHeader({
  proposal,
  variant,
  expanded,
  onToggle,
}: {
  proposal: CapabilityProposalPublic
  variant: Exclude<CardVariant, "generic">
  /** Set on collapsed final states only: the chevron that reveals blocks 2–5. */
  expanded?: boolean
  onToggle?: () => void
}) {
  const item = proposal.item
  const kind = (item?.kind || proposal.kind) as CapabilityItem["kind"]
  const Icon = KIND_ICON[kind] ?? PackageSearch
  const title = item?.title || VARIANT_TITLE[variant]
  const linked = variant !== "addon" ? item?.web_url : undefined
  // Version is an identity fact for addons and catalog agents only.
  const showVersion =
    !!item?.version &&
    (variant === "addon" || agentSubKind(proposal) === "catalog_agent")
  return (
    <div className="flex min-w-0 items-start gap-2">
      <Icon className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />
      <span className="sr-only">{KIND_WORD[kind] ?? "Addon"}:</span>
      <HeaderTitle title={title} href={linked} />
      {showVersion && item?.version && (
        <Badge variant="outline" className="h-5 shrink-0">
          {versionLabel(item.version)}
        </Badge>
      )}
      <span className="ml-auto flex shrink-0 items-center gap-1">
        <span className="mt-0.5 flex">
          <RowInfo
            facts={[
              variant === "addon" &&
                item?.digest &&
                `Digest ${shortDigest(item.digest)}`,
              `Reference ${proposal.ref}`,
            ]}
          />
        </span>
        {onToggle && (
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                variant="ghost"
                size="icon"
                className="-my-1 h-7 w-7"
                aria-expanded={!!expanded}
                aria-label={expanded ? "Hide details" : "Show details"}
                onClick={onToggle}
              >
                <ChevronDown
                  className={cn(
                    "h-4 w-4 transition-transform",
                    expanded && "rotate-180",
                  )}
                />
              </Button>
            </TooltipTrigger>
            <TooltipContent side="top" className="text-xs">
              {expanded ? "Hide details" : "Show details"}
            </TooltipContent>
          </Tooltip>
        )}
      </span>
    </div>
  )
}

function Glyph({
  icon: Icon,
  label,
}: {
  icon: typeof BadgeCheck
  label: string
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span className="inline-flex items-center">
          <Icon className="h-3.5 w-3.5 text-muted-foreground" />
          <span className="sr-only">{label}</span>
        </span>
      </TooltipTrigger>
      <TooltipContent side="top" className="text-xs">
        {label}
      </TooltipContent>
    </Tooltip>
  )
}

function Contents({ adds }: { adds: NonNullable<CapabilityItem["adds"]> }) {
  const shown = adds.slice(0, CONTENTS_SHOWN)
  const rest = adds.slice(CONTENTS_SHOWN)
  return (
    <span className="flex min-w-0 flex-wrap items-center gap-x-1">
      {shown.map((add, i) => {
        const Icon = ADD_ICON[add.type]
        return (
          <Fragment key={`${add.type}:${add.name}`}>
            {i > 0 && <span className="text-muted-foreground">·</span>}
            <span className="inline-flex min-w-0 items-center gap-1">
              {Icon && (
                <Icon className="h-3 w-3 shrink-0 text-muted-foreground" />
              )}
              <span className="sr-only">{ADD_WORD[add.type] ?? add.type}</span>
              <span className="truncate">{add.name}</span>
            </span>
          </Fragment>
        )
      })}
      {rest.length > 0 && (
        <Tooltip>
          <TooltipTrigger asChild>
            <span className="text-muted-foreground">· +{rest.length} more</span>
          </TooltipTrigger>
          <TooltipContent side="top" className="max-w-xs text-xs">
            {rest
              .map((a) => `${a.name} (${ADD_WORD[a.type] ?? a.type})`)
              .join(", ")}
          </TooltipContent>
        </Tooltip>
      )}
    </span>
  )
}

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <>
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="min-w-0">{children}</dd>
    </>
  )
}

/**
 * Blocks 2–6: what the catalog vouches for (summary, source, facts), then the
 * agent's own words in their labelled boxes. `reason` and `brief` are plain
 * text, here only — never markdown, a link, a toast or a label.
 */
export function CapabilityCardDetails({
  proposal,
}: {
  proposal: CapabilityProposalPublic
}) {
  const item = proposal.item
  const credentials = item?.requires?.credentials ?? []
  const adds = item?.adds ?? []
  const trust = item ? trustGlyph(item) : null
  // A knowledge row carries its source name as publisher too: print it once.
  const publisher =
    item?.publisher.name && item.publisher.name !== item.source.name
      ? item.publisher.name
      : null
  const brief =
    agentSubKind(proposal) === "own_agent" ? proposal.brief : undefined

  return (
    <>
      {item?.summary && (
        <p className="line-clamp-2 break-words text-muted-foreground">
          {item.summary}
        </p>
      )}

      {item && (
        <div className="flex min-w-0 flex-wrap items-center gap-x-1.5 text-xs text-muted-foreground">
          {publisher && (
            <>
              <span className="truncate">{publisher}</span>
              {item.publisher.verified && (
                <Glyph icon={BadgeCheck} label="Verified publisher" />
              )}
              <span>·</span>
            </>
          )}
          <span className="truncate">{item.source.name}</span>
          {trust && <Glyph icon={trust.icon} label={trust.label} />}
        </div>
      )}

      {item &&
        (adds.length > 0 || credentials.length > 0 || item.runs_code) && (
          <dl className="grid grid-cols-[5rem_1fr] gap-x-2 gap-y-1 text-xs">
            {adds.length > 0 && (
              <Fact label="Contents">
                <Contents adds={adds} />
              </Fact>
            )}
            {credentials.length > 0 && (
              <Fact label="Sign-in">
                <span className="flex min-w-0 flex-col">
                  {credentials.map((c) =>
                    c.oauth_app?.name ? (
                      <span key={c.slot} className="truncate">
                        {c.oauth_app.name}
                      </span>
                    ) : (
                      <Tooltip key={c.slot}>
                        <TooltipTrigger asChild>
                          <span className="truncate font-mono">{c.slot}</span>
                        </TooltipTrigger>
                        <TooltipContent
                          side="top"
                          className="max-w-xs break-all text-xs"
                        >
                          {c.slot}
                        </TooltipContent>
                      </Tooltip>
                    ),
                  )}
                </span>
              </Fact>
            )}
            {item.runs_code && (
              <Fact label="Code">
                <span className="inline-flex items-center gap-1">
                  <TerminalSquare className="h-3.5 w-3.5 shrink-0 text-warning" />
                  Runs its own code in the agent's environment
                </span>
              </Fact>
            )}
          </dl>
        )}

      {proposal.reason && (
        <p className="whitespace-pre-wrap break-words rounded-md bg-muted/50 px-2 py-1.5 text-xs">
          <span className="font-medium">Agent:</span> {proposal.reason}
        </p>
      )}

      {brief && (
        // The user approves this exact text before the click, so it is never
        // clamped: the box scrolls instead, keeping the card's height bounded.
        <p className="max-h-48 overflow-y-auto whitespace-pre-wrap break-words rounded-md bg-muted/50 px-2 py-1.5 pr-2 text-xs">
          <span className="font-medium">
            Agent's brief for {item?.title || "the agent"}:
          </span>{" "}
          {brief}
        </p>
      )}
    </>
  )
}
