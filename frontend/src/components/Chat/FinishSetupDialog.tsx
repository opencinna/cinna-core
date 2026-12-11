import { useIsMutating } from "@tanstack/react-query"
import { Link } from "@tanstack/react-router"
import { ListChecks } from "lucide-react"
import type { ReactNode } from "react"

import type { AgentPluginNeedsPublic, PluginNeedsItem } from "@/client"
import { PluginAccessClosedNotice } from "@/components/Agents/PluginAccessClosedNotice"
import { ListRowGroup } from "@/components/Common/ListRow"
import { GitHubSignInStep } from "@/components/GitHub/GitHubSignInStep"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Label } from "@/components/ui/label"
import {
  NEEDS_ACCESS_HINT,
  showsGitHubSignIn,
  signInFailed,
} from "@/utils/pluginNeeds"
import { FinishSetupMcpRow } from "./FinishSetupMcpRow"
import { FinishSetupRepositoryRow } from "./FinishSetupRepositoryRow"
import {
  AUTHORIZE_MUTATION_KEY,
  FinishSetupSlotRow,
} from "./FinishSetupSlotRow"

interface FinishSetupDialogProps {
  agentId: string
  needs: AgentPluginNeedsPublic | undefined
  /** The plugins of `needs` to show. */
  plugins: PluginNeedsItem[]
  open: boolean
  onOpenChange: (open: boolean) => void
  /** Where focus goes when the dialog's opener is gone. */
  onCloseAutoFocus?: (event: Event) => void
}

function dialogSentence(plugins: PluginNeedsItem[]): string {
  if (plugins.length !== 1) return "Do these steps and the plugins can work."
  const [{ title, ready }] = plugins
  return ready && !signInFailed(plugins[0])
    ? `${title} is set up.`
    : `Do these steps and ${title} can work.`
}

/**
 * S1: everything that keeps a plugin from working, and the fix for each. The
 * chat's strip opens it for the unfinished plugins and closes it when none is
 * left; an addon's row opens it for that one plugin, finished or not, and
 * leaves it open.
 */
export function FinishSetupDialog({
  agentId,
  needs,
  plugins,
  open,
  onOpenChange,
  onCloseAutoFocus,
}: FinishSetupDialogProps) {
  // Closing mid-authorize would open the sign-in popup over a gone dialog.
  const authorizing = useIsMutating({ mutationKey: AUTHORIZE_MUTATION_KEY }) > 0
  const hasCredentials = plugins.some((plugin) => plugin.credentials?.length)

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next && authorizing) return
        onOpenChange(next)
      }}
    >
      <DialogContent
        className="max-h-[85vh] overflow-y-auto overflow-x-hidden sm:max-w-lg [&>*]:min-w-0"
        onCloseAutoFocus={onCloseAutoFocus}
        // The first row control may carry a tooltip (R18): focus the body.
        onOpenAutoFocus={(event) => {
          event.preventDefault()
          ;(event.currentTarget as HTMLElement | null)?.focus()
        }}
      >
        <DialogHeader>
          <DialogTitle className="flex min-w-0 items-center gap-2">
            <ListChecks className="h-5 w-5 shrink-0" />
            Finish setup
          </DialogTitle>
          <DialogDescription className="break-words">
            {dialogSentence(plugins)}
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-4">
          {needs && (
            <PluginAccessClosedNotice agentId={agentId} needs={needs} />
          )}
          {needs && showsGitHubSignIn(needs.github, plugins) && (
            <GitHubSignInStep reconnect={needs.github.state === "reconnect"} />
          )}
          {plugins.map((plugin) => (
            <PluginSection
              key={plugin.link_id}
              agentId={agentId}
              plugin={plugin}
              heading={plugins.length > 1}
              githubConnected={needs?.github.state === "connected"}
            />
          ))}
        </div>

        <DialogFooter>
          <Button
            type="button"
            variant="outline"
            onClick={() => onOpenChange(false)}
          >
            Done
          </Button>
          {hasCredentials && (
            <Button asChild>
              <Link
                to="/agent/$agentId"
                params={{ agentId }}
                hash="credentials"
                onClick={() => onOpenChange(false)}
              >
                Open the Credentials tab
              </Link>
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

function PluginSection({
  agentId,
  plugin,
  heading,
  githubConnected,
}: {
  agentId: string
  plugin: PluginNeedsItem
  heading: boolean
  githubConnected: boolean
}) {
  const credentials = plugin.credentials ?? []
  const repositories = plugin.repositories ?? []
  const servers = plugin.mcp ?? []
  const labelled =
    [credentials, repositories, servers].filter((list) => list.length > 0)
      .length > 1

  return (
    <section className="space-y-3">
      {heading && (
        <h3 className="truncate text-sm font-medium">{plugin.title}</h3>
      )}
      {credentials.length > 0 && (
        <NeedList label={labelled ? "Credentials" : null}>
          {credentials.map((issue) => (
            <FinishSetupSlotRow
              key={`${issue.type}:${issue.slot}`}
              agentId={agentId}
              issue={issue}
            />
          ))}
        </NeedList>
      )}
      {repositories.length > 0 && (
        <NeedList
          label={labelled ? "Repositories" : null}
          hint={
            repositories.some(({ status }) => status === "needs_access")
              ? NEEDS_ACCESS_HINT
              : null
          }
        >
          {repositories.map((need) => (
            <FinishSetupRepositoryRow
              key={need.role}
              agentId={agentId}
              linkId={plugin.link_id}
              need={need}
              githubConnected={githubConnected}
            />
          ))}
        </NeedList>
      )}
      {servers.length > 0 && (
        <NeedList label={labelled ? "MCP servers" : null}>
          {servers.map((need) => (
            <FinishSetupMcpRow
              key={need.server}
              agentId={agentId}
              linkId={plugin.link_id}
              need={need}
            />
          ))}
        </NeedList>
      )}
    </section>
  )
}

function NeedList({
  label,
  hint,
  children,
}: {
  label: string | null
  hint?: string | null
  children: ReactNode
}) {
  return (
    <div className="space-y-1.5">
      {label && <Label>{label}</Label>}
      <ListRowGroup>{children}</ListRowGroup>
      {hint && <p className="text-xs text-muted-foreground">{hint}</p>}
    </div>
  )
}
