import { Loader2, Pencil, Power, PowerOff, Trash } from "lucide-react"

import type { OAuthAppAdminPublic } from "@/client"
import { RowActionsMenu } from "@/components/Common/RowActionsMenu"
import {
  DropdownMenuItem,
  DropdownMenuSeparator,
} from "@/components/ui/dropdown-menu"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { useRowPending } from "./oauthAppsApi"

export interface OAuthAppActions {
  onEdit: (app: OAuthAppAdminPublic) => void
  onSetEnabled: (app: OAuthAppAdminPublic, enabled: boolean) => void
  onDelete: (app: OAuthAppAdminPublic) => void
}

/**
 * The row's `⋯`: Edit · Disable / Enable · Delete. The confirm it opens is
 * owned by the list (a menu item unmounts on select). While a write on this
 * row is in flight the menu's slot shows a spinner naming it.
 */
export function OAuthAppActionsMenu({
  app,
  actions,
}: {
  app: OAuthAppAdminPublic
  actions: OAuthAppActions
}) {
  const pending = useRowPending(app)

  if (pending) {
    return (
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
    )
  }

  return (
    <RowActionsMenu label={`the OAuth application ${app.name}`}>
      <DropdownMenuItem onSelect={() => actions.onEdit(app)}>
        <Pencil />
        Edit
      </DropdownMenuItem>
      {app.enabled ? (
        <DropdownMenuItem onSelect={() => actions.onSetEnabled(app, false)}>
          <PowerOff />
          Disable
        </DropdownMenuItem>
      ) : (
        <DropdownMenuItem onSelect={() => actions.onSetEnabled(app, true)}>
          <Power />
          Enable
        </DropdownMenuItem>
      )}
      <DropdownMenuSeparator />
      <DropdownMenuItem
        variant="destructive"
        onSelect={() => actions.onDelete(app)}
      >
        <Trash />
        Delete
      </DropdownMenuItem>
    </RowActionsMenu>
  )
}
