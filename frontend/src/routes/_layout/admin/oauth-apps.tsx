import { useQueryClient } from "@tanstack/react-query"
import { createFileRoute, redirect } from "@tanstack/react-router"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"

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
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import { isLoggedIn } from "@/hooks/useAuth"
import { usePageHeader } from "@/routes/_layout"
import { APP_NAME } from "@/utils"

export const Route = createFileRoute("/_layout/admin/oauth-apps")({
  component: AdminOauthApps,
  head: () => ({
    meta: [{ title: `OAuth Applications - Admin - ${APP_NAME}` }],
  }),
  beforeLoad: async ({ context }) => {
    if (!isLoggedIn()) {
      throw redirect({ to: "/login" })
    }
    // context.user is populated by the _layout auth guard.
    const user = (context as { user?: { is_superuser?: boolean } }).user
    if (user && !user.is_superuser) {
      throw redirect({ to: "/" })
    }
  },
})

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

/** Mount-per-open state for a dialog: `key` changes on every open. */
function useDialogSession() {
  const [open, setOpen] = useState(false)
  const [key, setKey] = useState(0)
  const show = useCallback(() => {
    setKey((k) => k + 1)
    setOpen(true)
  }, [])
  return { open, key, show, setOpen }
}

function OAuthAppsList({
  apps,
  onAdd,
}: {
  apps: ReturnType<typeof useAdminOauthApps>
  onAdd: () => void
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
    return (
      <div className="flex flex-col items-center gap-3 py-16 text-center">
        <p className="text-sm text-muted-foreground">
          No OAuth applications yet. Add one so users can connect their accounts
          to it.
        </p>
        <Button onClick={onAdd}>Add application</Button>
      </div>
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

function AdminOauthApps() {
  const { setHeaderContent } = usePageHeader()
  const apps = useAdminOauthApps()
  const add = useDialogSession()
  const { show: showAdd } = add

  useEffect(() => {
    setHeaderContent(
      <>
        <div className="min-w-0">
          <h1 className="text-lg font-semibold truncate">OAuth Applications</h1>
          <p className="text-xs text-muted-foreground">
            Providers users can connect credentials to
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <Button onClick={showAdd}>Add application</Button>
        </div>
      </>,
    )
    return () => setHeaderContent(null)
  }, [setHeaderContent, showAdd])

  return (
    <div className="p-6 md:p-8 overflow-y-auto">
      <div className="mx-auto max-w-7xl">
        <OAuthAppsList apps={apps} onAdd={showAdd} />
      </div>
      <AddOAuthAppDialog
        key={`add-${add.key}`}
        open={add.open}
        onOpenChange={add.setOpen}
        redirectUri={apps.data?.redirect_uri}
      />
    </div>
  )
}
