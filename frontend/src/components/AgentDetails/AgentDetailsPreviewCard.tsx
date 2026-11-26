import useCustomToast from "@/hooks/useCustomToast"
import { getErrorMessage } from "@/utils"

import { AgentDetailsCard } from "./AgentDetailsCard"
import { useAgentDetails } from "./useAgentDetails"

/**
 * S3 — the owner's preview of what installers will see, read from the
 * current workspace (the live cache), on the Bundle tab where publishing
 * happens. It lists Details-file problems so they are fixed before a publish;
 * only the owner sees them (the Bundle tab is hidden from foreign installs).
 * Publishing invalidates `["agent", id]`, which prefixes this query's key.
 */
export function AgentDetailsPreviewCard({
  agentId,
  agentName,
}: {
  agentId: string
  agentName: string
}) {
  const details = useAgentDetails(agentId)
  const { showErrorToast } = useCustomToast()

  // With a document on screen the card shows the last good copy, so a failed
  // refresh would otherwise say nothing.
  const refreshNow = async () => {
    const result = await details.refetch()
    if (result.isError)
      showErrorToast(
        getErrorMessage(result.error, "Couldn't refresh the details"),
      )
  }

  return (
    <AgentDetailsCard
      details={details.data}
      isLoading={details.isLoading}
      error={details.error}
      onRetry={() => details.refetch()}
      subjectName={agentName}
      title="Details preview"
      description="What people see on the install page, from the current workspace."
      showWarnings
      refresh={{
        onRefresh: refreshNow,
        isRefreshing: details.isFetching,
      }}
    />
  )
}
