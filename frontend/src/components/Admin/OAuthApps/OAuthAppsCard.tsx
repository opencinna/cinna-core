import { useQueryClient } from "@tanstack/react-query"
import { Plus } from "lucide-react"
import { useCallback, useMemo, useRef, useState } from "react"
import type { OAuthAppAdminPublic } from "@/client"
import { AddOAuthAppDialog } from "@/components/Admin/OAuthApps/AddOAuthAppDialog"
import { DeleteOAuthAppDialog } from "@/components/Admin/OAuthApps/DeleteOAuthAppDialog"
import { EditOAuthAppSheet } from "@/components/Admin/OAuthApps/EditOAuthAppSheet"
import {
  appTitleId,
  getOAuthAppColumns,
} from "@/components/Admin/OAuthApps/oauthAppColumns"
import {
  isRowPending,
  useAdminOauthApps,
  useSetOauthAppEnabled,
} from "@/components/Admin/OAuthApps/oauthAppsApi"
import { DataTable } from "@/components/Common/DataTable"
import { EMBEDDED_PAGE_SIZE } from "@/components/Common/DataTablePagination"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import { OAUTH_APP_ICON } from "@/components/Credentials/credentialTypes"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Skeleton } from "@/components/ui/skeleton"
import { useDialogSession } from "@/hooks/useDialogSession"

type App = OAuthAppAdminPublic

function PendingRows() {
  return (
    <div className="space-y-2">
      {Array.from({ length: 5 }).map((_, index) => (
        <Skeleton key={index} className="h-[48px] w-full" />
      ))}
    </div>
  )
}

function OAuthAppsList({
  apps,
}: {
  apps: ReturnType<typeof useAdminOauthApps>
}) {
  const setEnabled = useSetOauthAppEnabled()
  const queryClient = useQueryClient()
  const [editTarget, setEditTarget] = useState<App | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<App | null>(null)
  const listRef = useRef<HTMLDivElement>(null)

  const toggle = useCallback(
    (app: App, enabled: boolean) => {
      setEnabled.mutate({ app, enabled })
      // The menu trigger becomes the pending spinner; focus goes to the
      // row's title once the menu has handed it back to the trigger.
      setTimeout(() => document.getElementById(appTitleId(app.id))?.focus(), 0)
    },
    [setEnabled.mutate],
  )

  const columns = useMemo(
    () =>
      getOAuthAppColumns({
        onEdit: setEditTarget,
        onSetEnabled: toggle,
        onDelete: setDeleteTarget,
      }),
    [toggle],
  )

  if (apps.isError && apps.data === undefined) {
    return (
      <QueryErrorAlert
        error={apps.error}
        fallback="Couldn't load OAuth applications"
        onRetry={() => apps.refetch()}
      />
    )
  }

  if (apps.data === undefined) return <PendingRows />

  if (apps.data.data.length === 0) {
    // One sentence, no button: the card header carries Add.
    return (
      <p className="py-8 text-center text-sm text-muted-foreground">
        No OAuth applications yet — add one so users can connect their accounts
        to it.
      </p>
    )
  }

  // Re-read the targets so a refetch that changes a row reaches its dialog.
  const latest = (target: App | null) =>
    target
      ? (apps.data?.data.find((app) => app.id === target.id) ?? target)
      : null
  const deleteApp = latest(deleteTarget)

  return (
    <div ref={listRef} tabIndex={-1} className="outline-none">
      <DataTable
        autoResetPageIndex={false}
        columns={columns}
        data={apps.data.data}
        getRowId={(app) => app.id}
        tableClassName="table-fixed"
        initialPageSize={EMBEDDED_PAGE_SIZE}
        itemLabel="applications"
        onRowClick={(app) => {
          // A row with a write in flight is not a way into it.
          if (!isRowPending(queryClient, app.id)) setEditTarget(app)
        }}
      />

      {editTarget && (
        <EditOAuthAppSheet
          key={editTarget.id}
          app={editTarget}
          onClose={() => setEditTarget(null)}
        />
      )}

      {deleteApp && (
        <DeleteOAuthAppDialog
          app={deleteApp}
          onClose={() => setDeleteTarget(null)}
          onDisable={(app) => toggle(app, false)}
          onReturnFocus={(deleted) => {
            const title = deleted
              ? null
              : document.getElementById(appTitleId(deleteApp.id))
            ;(title ?? listRef.current)?.focus()
          }}
        />
      )}
    </div>
  )
}

/**
 * The OAuth providers users connect `oauth2_app` credentials to. Deliberately
 * one card for one kind: it is the seed of a later credential-providers card,
 * not a generic provider abstraction yet.
 *
 * The card owns the query because the Add dialog needs its `redirect_uri`.
 */
export function OAuthAppsCard() {
  const apps = useAdminOauthApps()
  const add = useDialogSession()

  return (
    <Card>
      <CardHeader className="pb-3">
        <div className="flex items-center justify-between gap-2">
          <CardTitle className="flex items-center gap-2 min-w-0">
            <OAUTH_APP_ICON className="h-5 w-5" />
            OAuth Applications
          </CardTitle>
          <Button size="sm" onClick={add.show}>
            <Plus className="mr-1 h-4 w-4" />
            Add application
          </Button>
        </div>
        <CardDescription>
          Providers users connect their OAuth credentials to.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <OAuthAppsList apps={apps} />
      </CardContent>
      <AddOAuthAppDialog
        key={`add-${add.key}`}
        open={add.open}
        onOpenChange={add.setOpen}
        redirectUri={apps.data?.redirect_uri}
      />
    </Card>
  )
}
