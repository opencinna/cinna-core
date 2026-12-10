import { Link } from "@tanstack/react-router"

import type { OAuthAppPublic } from "@/client"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { cn } from "@/lib/utils"
import { OAUTH_APP_ICON } from "./credentialTypes"
import type { useEnabledOauthApps } from "./useEnabledOauthApps"

/** Search haystack for one app pill (S3). */
export function oauthAppMatches(app: OAuthAppPublic, query: string): boolean {
  if (!query) return true
  return `${app.name} ${app.description || ""} oauth oauth2 sso application applications`
    .toLowerCase()
    .includes(query)
}

/**
 * One pill per enabled OAuth application, inside the picker's "Applications"
 * group (S3). While the list is loading, failed or empty it says so in one
 * line. While loading or empty that line is left out of a search (a search
 * shows matches or nothing); a failure is said whatever the search.
 */
export function OAuthAppPills({
  apps,
  query,
  badgeClass,
  pendingAppId,
  disabled,
  isSuperuser,
  onPick,
  onLeave,
}: {
  apps: ReturnType<typeof useEnabledOauthApps>
  query: string
  badgeClass: string
  pendingAppId: string | null
  disabled: boolean
  isSuperuser: boolean
  onPick: (app: OAuthAppPublic) => void
  /** The picker closes before navigating to the admin page. */
  onLeave: () => void
}) {
  if (apps.data === undefined) {
    if (apps.isError) {
      return (
        <p className="flex items-center gap-1 text-xs text-muted-foreground">
          Couldn't load OAuth applications.
          <Button
            type="button"
            variant="link"
            size="sm"
            className="h-auto p-0 text-xs"
            onClick={() => apps.refetch()}
          >
            Retry
          </Button>
        </p>
      )
    }
    if (query) return null
    return <Skeleton className="h-8 w-28 rounded-full" />
  }

  const matches = apps.data.data.filter((app) => oauthAppMatches(app, query))

  if (apps.data.data.length === 0) {
    if (query) return null
    return isSuperuser ? (
      <p className="text-xs text-muted-foreground">
        No OAuth applications yet — add one in{" "}
        <Link
          to="/admin/server-configuration"
          hash="credentials"
          onClick={onLeave}
          className="underline underline-offset-2 hover:text-foreground"
        >
          Admin › Server Configuration › Credentials
        </Link>
        .
      </p>
    ) : (
      <p className="text-xs text-muted-foreground">
        No OAuth applications yet — ask an administrator to add one.
      </p>
    )
  }

  const Icon = OAUTH_APP_ICON
  return (
    <>
      {matches.map((app) => {
        const pending = pendingAppId === app.id
        const pill = (
          <button
            key={app.id}
            type="button"
            disabled={disabled}
            onClick={() => onPick(app)}
            className={cn(
              "inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-sm font-medium transition-colors",
              badgeClass,
              "disabled:opacity-50 disabled:cursor-not-allowed",
              pending && "ring-2 ring-offset-1 ring-current/40",
            )}
          >
            <Icon className="h-3.5 w-3.5 shrink-0" />
            <span>{app.name}</span>
            {pending && (
              <span className="ml-1 inline-block h-3 w-3 animate-spin rounded-full border-2 border-current border-t-transparent" />
            )}
          </button>
        )
        if (!app.description) return pill
        return (
          <Tooltip key={app.id}>
            <TooltipTrigger asChild>{pill}</TooltipTrigger>
            <TooltipContent side="top" className="max-w-xs text-xs">
              {app.description}
            </TooltipContent>
          </Tooltip>
        )
      })}
    </>
  )
}
