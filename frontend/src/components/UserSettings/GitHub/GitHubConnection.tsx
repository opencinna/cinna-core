import { LogOut, RefreshCw } from "lucide-react"
import { useState } from "react"

import type { GitHubStatusPublic } from "@/client"
import { PendingSlot } from "@/components/Catalog/PendingSlot"
import { ListRow, ListRowGroup } from "@/components/Common/ListRow"
import { PreviewList } from "@/components/Common/PreviewList"
import { RowActionsMenu } from "@/components/Common/RowActionsMenu"
import { Button } from "@/components/ui/button"
import {
  DropdownMenuItem,
  DropdownMenuSeparator,
} from "@/components/ui/dropdown-menu"
import { Label } from "@/components/ui/label"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import useCustomToast from "@/hooks/useCustomToast"
import {
  useGitHubRefresh,
  useRefreshGitHubOnReturn,
} from "@/hooks/useGitHubStatus"
import { getErrorMessage } from "@/utils"
import { GitHubInstallationRow } from "./GitHubInstallationRow"

const COULD_NOT_CHECK = "Couldn't read your repository access from GitHub."

/** S4, connected: the account, and what it lets Cinna reach. */
export function GitHubConnection({
  status,
  onSignOut,
}: {
  status: GitHubStatusPublic
  onSignOut: () => void
}) {
  const [sheetOpen, setSheetOpen] = useState(false)
  const { showErrorToast } = useCustomToast()
  const refresh = useGitHubRefresh()
  const onLeave = useRefreshGitHubOnReturn()

  const installations = status.installations ?? []
  const installUrl = status.install_url
  // Signed in, but GitHub has not told us what we reach: not "nothing".
  const unknown = installations.length === 0 && !status.coverage_checked_at

  const checkAgain = () =>
    refresh.mutate(undefined, {
      onError: (error) =>
        showErrorToast(getErrorMessage(error, COULD_NOT_CHECK)),
    })

  return (
    <>
      <ListRowGroup>
        <ListRow
          status={{ tone: "on", label: "Connected" }}
          title={status.login || "GitHub"}
        >
          {refresh.isPending ? (
            <PendingSlot label="Checking…" />
          ) : (
            <RowActionsMenu
              label={`the GitHub account ${status.login || ""}`.trim()}
            >
              <DropdownMenuItem onSelect={checkAgain}>
                <RefreshCw className="h-4 w-4" />
                Check again
              </DropdownMenuItem>
              <DropdownMenuSeparator />
              <DropdownMenuItem variant="destructive" onSelect={onSignOut}>
                <LogOut className="h-4 w-4" />
                Sign out
              </DropdownMenuItem>
            </RowActionsMenu>
          )}
        </ListRow>
      </ListRowGroup>

      {unknown ? (
        <p className="text-sm text-muted-foreground">{COULD_NOT_CHECK}</p>
      ) : installations.length === 0 ? (
        <div className="space-y-3">
          <p className="text-sm text-muted-foreground">
            Cinna's GitHub app has no access to any account yet.
          </p>
          {installUrl && (
            <Button size="sm" asChild>
              <a
                href={installUrl}
                target="_blank"
                rel="noopener noreferrer"
                onClick={onLeave}
              >
                Allow access
              </a>
            </Button>
          )}
        </div>
      ) : (
        <div className="space-y-2">
          <Label>Repository access</Label>
          <p className="text-xs text-muted-foreground">
            A command your agent runs can reach every repository allowed here,
            so allow only the ones your agents need.
          </p>
          <PreviewList
            items={installations}
            getKey={(item) => item.manage_url}
            renderItem={(item) => (
              <GitHubInstallationRow installation={item} onManage={onLeave} />
            )}
            errorFallback={COULD_NOT_CHECK}
            empty={null}
            onShowAll={() => setSheetOpen(true)}
          />
          {installUrl && (
            <Button variant="link" size="sm" className="px-0" asChild>
              <a
                href={installUrl}
                target="_blank"
                rel="noopener noreferrer"
                onClick={onLeave}
              >
                Allow access for another account
              </a>
            </Button>
          )}
        </div>
      )}

      <Sheet open={sheetOpen} onOpenChange={setSheetOpen}>
        <SheetContent side="right" className="w-full sm:max-w-lg">
          <SheetHeader>
            <SheetTitle>Repository access</SheetTitle>
            <SheetDescription>
              {installations.length === 1
                ? "1 GitHub account"
                : `${installations.length} GitHub accounts`}
            </SheetDescription>
          </SheetHeader>
          <div className="flex-1 overflow-y-auto pb-4 pl-4 pr-6">
            <ListRowGroup>
              {installations.map((item) => (
                <GitHubInstallationRow
                  key={item.manage_url}
                  installation={item}
                  onManage={onLeave}
                />
              ))}
            </ListRowGroup>
          </div>
        </SheetContent>
      </Sheet>
    </>
  )
}
