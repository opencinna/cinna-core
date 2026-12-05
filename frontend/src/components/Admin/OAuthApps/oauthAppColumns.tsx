import type { ColumnDef } from "@tanstack/react-table"

import type { OAuthAppAdminPublic } from "@/client"
import { RelativeTime } from "@/components/Common/RelativeTime"
import { StatusDot } from "@/components/Common/StatusDot"
import { OAUTH_APP_ICON } from "@/components/Credentials/credentialTypes"
import {
  type OAuthAppActions,
  OAuthAppActionsMenu,
} from "./OAuthAppActionsMenu"
import { clientLabel, endpointHost } from "./oauthAppDraft"
import { credentialCountLabel, useRowPending } from "./oauthAppsApi"

type App = OAuthAppAdminPublic

/** The row's title button — also where focus lands after a menu write. */
export const appTitleId = (appId: string) => `oauth-app-title-${appId}`

/**
 * The row's real control: keyboard and screen readers reach the Edit Sheet
 * here, the row click is the enhancement. Inert while a write is in flight.
 */
function AppTitleButton({ app, onOpen }: { app: App; onOpen: () => void }) {
  const pending = useRowPending(app) !== null
  return (
    <button
      type="button"
      id={appTitleId(app.id)}
      className="block max-w-full truncate text-left text-sm font-medium hover:underline aria-disabled:cursor-default aria-disabled:no-underline"
      aria-disabled={pending || undefined}
      onClick={() => {
        if (!pending) onOpen()
      }}
    >
      {app.name}
    </button>
  )
}

/**
 * The OAuth applications list (S1): Application · Status · Client ·
 * Credentials · Updated · ⋯. Updated drops below `xl`, so 1024 keeps four.
 */
export function getOAuthAppColumns(actions: OAuthAppActions): ColumnDef<App>[] {
  const Icon = OAUTH_APP_ICON
  return [
    {
      id: "application",
      header: "Application",
      meta: { className: "max-w-0" },
      cell: ({ row }) => {
        const app = row.original
        return (
          <div className="flex min-w-0 items-center gap-3">
            <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-md border bg-muted/50">
              <Icon className="h-3.5 w-3.5 text-muted-foreground" />
            </span>
            <div className="min-w-0">
              <AppTitleButton app={app} onOpen={() => actions.onEdit(app)} />
              <p className="truncate font-mono text-xs text-muted-foreground">
                {endpointHost(app.authorization_endpoint)}
              </p>
            </div>
          </div>
        )
      },
    },
    {
      id: "status",
      header: "Status",
      meta: { className: "w-28" },
      cell: ({ row }) =>
        row.original.enabled ? (
          <StatusDot tone="on" label="Enabled" />
        ) : (
          <StatusDot tone="off" label="Disabled" />
        ),
    },
    {
      id: "client",
      header: "Client",
      meta: { className: "w-40" },
      cell: ({ row }) => (
        <span className="block truncate text-sm">
          {clientLabel(row.original)}
        </span>
      ),
    },
    {
      id: "credentials",
      header: "Credentials",
      meta: { className: "w-28" },
      cell: ({ row }) => (
        <span className="text-sm text-muted-foreground">
          {credentialCountLabel(row.original.credential_count)}
        </span>
      ),
    },
    {
      id: "updated",
      header: "Updated",
      meta: { className: "hidden xl:table-cell w-36" },
      cell: ({ row }) => (
        <RelativeTime
          timestamp={row.original.updated_at}
          showTooltip
          className="text-sm text-muted-foreground"
        />
      ),
    },
    {
      id: "actions",
      header: () => <span className="sr-only">Actions</span>,
      meta: { className: "w-12" },
      cell: ({ row }) => (
        <div className="flex justify-end">
          <OAuthAppActionsMenu app={row.original} actions={actions} />
        </div>
      ),
    },
  ]
}
