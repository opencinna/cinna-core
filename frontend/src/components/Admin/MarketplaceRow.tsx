import { Link, useNavigate } from "@tanstack/react-router"
import {
  GraduationCap,
  ListChecks,
  Loader2,
  PackageX,
  Puzzle,
  Users,
} from "lucide-react"

import type { LLMPluginMarketplacePublic, MarketplaceStatus } from "@/client"
import {
  isRowBackgroundClick,
  ListRow,
  RowFlag,
  RowInfo,
  type RowStatus,
} from "@/components/Common/ListRow"
import { formatRelativeTimestamp } from "@/components/Common/RelativeTime"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { useMarketplaceRowPending } from "@/hooks/useMarketplaceSync"
import { marketplaceFormatLabel } from "@/utils/marketplace"
import { pluralize } from "@/utils/pluralize"
import { MarketplaceActionsMenu } from "./MarketplaceActionsMenu"

type Marketplace = LLMPluginMarketplacePublic

/**
 * The sync verdict as the row's leading dot. Typed by the generated union, so
 * a new status is a compile error here; a value from a newer server than this
 * client reads as pending (contract: unknown statuses read as pending).
 */
function syncStatus(marketplace: Marketplace): RowStatus {
  const byStatus: Record<MarketplaceStatus, RowStatus> = {
    connected: { tone: "on", label: "Connected" },
    pending: { tone: "warning", label: "Waiting for first sync" },
    syncing: { tone: "warning", label: "Syncing…" },
    error: {
      tone: "error",
      label: `Sync failed — ${marketplace.status_message || "no detail from the server"}`,
    },
    disconnected: { tone: "off", label: "Disconnected" },
  }
  return byStatus[marketplace.status] ?? byStatus.pending
}

/** "github.com/org/repo" — the repository without its scheme. */
function bareUrl(url: string): string {
  return url.replace(/^[a-z][a-z0-9+.-]*:\/\//i, "")
}

/**
 * One marketplace in the Addon Marketplaces card: dot · name · flags · `⋯`.
 * The name is the link to the detail page (the real control); a click on the
 * rest of the row goes to the same place. Everything the old table printed in
 * columns is a flag or a line in the row's details tooltip.
 */
export function MarketplaceRow({ marketplace }: { marketplace: Marketplace }) {
  const navigate = useNavigate()
  const pending = useMarketplaceRowPending(marketplace.id)
  const status = syncStatus(marketplace)
  const isSkills = marketplace.type === "skills"
  const lastSynced = marketplace.last_sync_at
    ? formatRelativeTimestamp(marketplace.last_sync_at)
    : null

  return (
    // biome-ignore lint/a11y/noStaticElementInteractions: the name link is the row's keyboard control; this click is the pointer enhancement (§2 Rows that open Details).
    // biome-ignore lint/a11y/useKeyWithClickEvents: as above — keyboard users reach the same route through the name link.
    <div
      className="cursor-pointer"
      onClick={(event) => {
        if (!isRowBackgroundClick(event)) return
        // A row with a write in flight is not a way into it.
        if (pending) return
        void navigate({
          to: "/admin/marketplace/$marketplaceId",
          params: { marketplaceId: marketplace.id },
        })
      }}
    >
      <ListRow
        status={status}
        muted={marketplace.status === "disconnected"}
        title={
          <Link
            to="/admin/marketplace/$marketplaceId"
            params={{ marketplaceId: marketplace.id }}
            className="hover:underline"
          >
            {marketplace.name}
          </Link>
        }
        flags={
          <>
            <RowFlag
              icon={isSkills ? GraduationCap : Puzzle}
              label={marketplaceFormatLabel(marketplace.type)}
            />
            {marketplace.public_discovery && (
              <RowFlag
                icon={Users}
                label="Public — every user can discover it"
              />
            )}
            {marketplace.access_mode === "allowlist" && (
              <RowFlag
                icon={ListChecks}
                label="Allowlist — users see only the entries you approve"
              />
            )}
            {marketplace.status === "connected" &&
              marketplace.plugin_count === 0 && (
                <RowFlag
                  icon={PackageX}
                  tone="warning"
                  label="Synced, but no entries were found — check the format"
                />
              )}
            <RowInfo
              facts={[
                bareUrl(marketplace.url),
                marketplace.git_branch && `Branch ${marketplace.git_branch}`,
                pluralize(marketplace.plugin_count ?? 0, "entry", "entries"),
                lastSynced && `Last synced ${lastSynced}`,
              ]}
            />
          </>
        }
      >
        {pending ? (
          <Tooltip>
            <TooltipTrigger asChild>
              <span
                className="flex h-7 w-7 items-center justify-center"
                aria-live="polite"
              >
                <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" />
                <span className="sr-only">{pending}</span>
              </span>
            </TooltipTrigger>
            <TooltipContent side="top" className="text-xs">
              {pending}
            </TooltipContent>
          </Tooltip>
        ) : (
          <MarketplaceActionsMenu marketplace={marketplace} />
        )}
      </ListRow>
    </div>
  )
}
