import { Plus } from "lucide-react"
import { type RefObject, useCallback, useMemo, useRef, useState } from "react"
import type { OAuthAppAdminPublic } from "@/client"
import { AddOAuthAppDialog } from "@/components/Admin/OAuthApps/AddOAuthAppDialog"
import { DeleteOAuthAppDialog } from "@/components/Admin/OAuthApps/DeleteOAuthAppDialog"
import { EditOAuthAppSheet } from "@/components/Admin/OAuthApps/EditOAuthAppSheet"
import type { OAuthAppActions } from "@/components/Admin/OAuthApps/OAuthAppActionsMenu"
import {
  appTitleId,
  OAuthAppRow,
} from "@/components/Admin/OAuthApps/OAuthAppRow"
import {
  useAdminOauthApps,
  useSetOauthAppEnabled,
} from "@/components/Admin/OAuthApps/oauthAppsApi"
import { CompactPager, useCompactPage } from "@/components/Common/CompactPager"
import { ListRowGroup } from "@/components/Common/ListRow"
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
        <Skeleton key={index} className="h-10 w-full rounded-md" />
      ))}
    </div>
  )
}

function OAuthAppsList({
  apps,
  addButtonRef,
}: {
  apps: ReturnType<typeof useAdminOauthApps>
  /** Focus target when a delete leaves no list to return to. */
  addButtonRef: RefObject<HTMLButtonElement | null>
}) {
  const setEnabled = useSetOauthAppEnabled()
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

  const actions = useMemo<OAuthAppActions>(
    () => ({
      onEdit: setEditTarget,
      onSetEnabled: toggle,
      onDelete: setDeleteTarget,
    }),
    [toggle],
  )
  const { pageItems, pager } = useCompactPage(apps.data?.data ?? [])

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
      <ListRowGroup>
        {pageItems.map((app) => (
          <OAuthAppRow key={app.id} app={app} actions={actions} />
        ))}
      </ListRowGroup>
      <CompactPager {...pager} noun="applications" />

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
            // Deleting the only application swaps the list for the empty
            // message, possibly after this dialog has already closed.
            const wasLast =
              deleted && apps.data?.data.every((app) => app.id === deleteApp.id)
            const fallback = wasLast ? null : listRef.current
            ;(title ?? fallback ?? addButtonRef.current)?.focus()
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
  const addButtonRef = useRef<HTMLButtonElement>(null)

  return (
    <Card>
      <CardHeader className="pb-3">
        <div className="flex items-center justify-between gap-2">
          <CardTitle className="flex items-center gap-2 min-w-0">
            <OAUTH_APP_ICON className="h-5 w-5" />
            OAuth Applications
          </CardTitle>
          {/* Half-width header (§2 Card header): visible "Add", the full
              phrase as the accessible name — the title names the noun. */}
          <Button
            ref={addButtonRef}
            size="sm"
            className="shrink-0"
            aria-label="Add application"
            onClick={add.show}
          >
            <Plus className="mr-1 h-4 w-4" />
            Add
          </Button>
        </div>
        <CardDescription>
          Providers users connect their OAuth credentials to.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <OAuthAppsList apps={apps} addButtonRef={addButtonRef} />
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
