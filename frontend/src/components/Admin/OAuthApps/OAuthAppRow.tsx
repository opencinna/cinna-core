import { useQueryClient } from "@tanstack/react-query"

import type { OAuthAppAdminPublic } from "@/client"
import {
  isRowBackgroundClick,
  ListRow,
  RowInfo,
} from "@/components/Common/ListRow"
import { formatRelativeTimestamp } from "@/components/Common/RelativeTime"
import { pluralize } from "@/utils/pluralize"
import {
  type OAuthAppActions,
  OAuthAppActionsMenu,
} from "./OAuthAppActionsMenu"
import { clientLabel, endpointHost } from "./oauthAppDraft"
import { isRowPending, useRowPending } from "./oauthAppsApi"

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

/** "3 credentials" / "No credentials" — the count carries its unit. */
function credentialsFact(count: number | undefined): string {
  return count
    ? pluralize(count, "credential", "credentials")
    : "No credentials"
}

/**
 * One provider in the OAuth Applications card: dot · name · details · `⋯`,
 * the barest of the compact rows. Endpoints, scopes and the client live in
 * the Edit Sheet the title (or a click on the row) opens.
 */
export function OAuthAppRow({
  app,
  actions,
}: {
  app: App
  actions: OAuthAppActions
}) {
  const queryClient = useQueryClient()
  const updated = formatRelativeTimestamp(app.updated_at)

  return (
    // biome-ignore lint/a11y/noStaticElementInteractions: the title button is the row's keyboard control; this click is the pointer enhancement (§2 Rows that open Details).
    // biome-ignore lint/a11y/useKeyWithClickEvents: as above — keyboard users open the same Sheet through the title button.
    <div
      className="cursor-pointer"
      onClick={(event) => {
        if (!isRowBackgroundClick(event)) return
        // A row with a write in flight is not a way into it.
        if (!isRowPending(queryClient, app.id)) actions.onEdit(app)
      }}
    >
      <ListRow
        status={
          app.enabled
            ? { tone: "on", label: "Enabled" }
            : { tone: "off", label: "Disabled" }
        }
        muted={!app.enabled}
        title={<AppTitleButton app={app} onOpen={() => actions.onEdit(app)} />}
        flags={
          <RowInfo
            facts={[
              endpointHost(app.authorization_endpoint),
              `Client: ${clientLabel(app)}`,
              credentialsFact(app.credential_count),
              updated && `Updated ${updated}`,
            ]}
          />
        }
      >
        <OAuthAppActionsMenu app={app} actions={actions} />
      </ListRow>
    </div>
  )
}
