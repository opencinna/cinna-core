import type { ReactNode } from "react"

import type { PluginNeedsRepository } from "@/client"
import { PendingSlot } from "@/components/Catalog/PendingSlot"
import { RepositoryNeedRow } from "@/components/Catalog/RepositoryNeedRow"
import { RepositoryPicker } from "@/components/GitHub/RepositoryPicker"
import { Button } from "@/components/ui/button"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import {
  isRepositoryConflict,
  useSetPluginRepository,
} from "@/hooks/useAgentPluginNeeds"
import useCustomToast from "@/hooks/useCustomToast"
import { getErrorMessage } from "@/utils"
import { repositoryRowCopy, shortUrl } from "@/utils/pluginNeeds"

interface FinishSetupRepositoryRowProps {
  agentId: string
  linkId: string
  need: PluginNeedsRepository
  githubConnected: boolean
}

/**
 * One repository of an installed plugin, with the one thing its owner can do
 * about it. The GitHub sign-in isn't here: it is one step for all of them,
 * above the rows.
 */
export function FinishSetupRepositoryRow({
  agentId,
  linkId,
  need,
  githubConnected,
}: FinishSetupRepositoryRowProps) {
  const { showErrorToast } = useCustomToast()
  const confirm = useSetPluginRepository(agentId, linkId, need.role)

  const url = need.url
  let action: ReactNode = null
  if (need.status === "needs_choice" && need.fixed && url) {
    action = confirm.isPending ? (
      <PendingSlot label="Saving…" />
    ) : (
      <Button
        type="button"
        size="sm"
        aria-label={`Confirm the ${need.role} repository ${shortUrl(url)}`}
        onClick={() =>
          confirm.mutate(
            { url, access: need.access },
            {
              onError: (error) => {
                if (isRepositoryConflict(error)) return
                showErrorToast(
                  getErrorMessage(error, "Couldn't confirm the repository"),
                )
              },
            },
          )
        }
      >
        Confirm
      </Button>
    )
  } else if (!need.fixed && need.status === "needs_choice") {
    action = githubConnected ? (
      <RepositoryPicker agentId={agentId} linkId={linkId} need={need} />
    ) : (
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            type="button"
            size="sm"
            aria-disabled
            aria-label={`Choose the ${need.role} repository`}
            className="cursor-not-allowed opacity-50 hover:bg-primary"
          >
            Choose
          </Button>
        </TooltipTrigger>
        <TooltipContent side="top" className="text-xs">
          Sign in to GitHub first
        </TooltipContent>
      </Tooltip>
    )
  } else if (!need.fixed && need.status === "ready") {
    action = <RepositoryPicker agentId={agentId} linkId={linkId} need={need} />
  } else if (need.status === "needs_access" && need.install_url) {
    action = (
      <>
        {url && !need.fixed && (
          <RepositoryPicker agentId={agentId} linkId={linkId} need={need} />
        )}
        <Button size="sm" asChild>
          {/* Coming back to this window reads the status again. */}
          <a
            href={need.install_url}
            target="_blank"
            rel="noopener noreferrer"
            aria-label={`Allow access to the ${need.role} repository`}
          >
            Allow access
          </a>
        </Button>
      </>
    )
  }

  return (
    <RepositoryNeedRow
      need={need}
      {...repositoryRowCopy(need, true)}
      wrapMeta={need.status === "needs_choice" && need.fixed}
      action={action}
    />
  )
}
