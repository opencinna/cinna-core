import { Link } from "@tanstack/react-router"
import { CheckCircle2 } from "lucide-react"
import type { ReactNode } from "react"

import type { CapabilityProposalPublic } from "@/client"
import { agentSubKind, outcomeString } from "@/utils/capabilities"
import { StatusLine } from "./CapabilityCardParts"

const LINK_CLASS = "hover:underline"

/**
 * S3 ready line of an agent card. Links are in-app and same-tab: the chat is
 * in history, so Back returns to it. Outcome fields are read defensively —
 * a missing id drops the link, never the sentence.
 */
export function CapabilityAgentReadyLine({
  proposal,
}: {
  proposal: CapabilityProposalPublic
}) {
  const title = proposal.item?.title || "the agent"
  let sentence: ReactNode

  switch (agentSubKind(proposal)) {
    case "own_agent": {
      const agentName = outcomeString(proposal, "agent_name") || title
      const taskId = outcomeString(proposal, "task_id")
      const taskRef = outcomeString(proposal, "task_ref")
      sentence = (
        <>
          Delegated to {agentName}
          {taskRef && (
            <>
              {" "}
              as task{" "}
              {taskId ? (
                <Link
                  to="/task/$taskId"
                  params={{ taskId }}
                  className={LINK_CLASS}
                >
                  {taskRef}
                </Link>
              ) : (
                taskRef
              )}
            </>
          )}
        </>
      )
      break
    }
    case "catalog_agent": {
      const agentName = outcomeString(proposal, "agent_name") || title
      const agentId = outcomeString(proposal, "agent_id")
      sentence = (
        <>
          Installed as{" "}
          {agentId ? (
            <Link
              to="/agent/$agentId"
              params={{ agentId }}
              className={LINK_CLASS}
            >
              {agentName}
            </Link>
          ) : (
            agentName
          )}
        </>
      )
      break
    }
    default:
      sentence =
        "Connected — its tools are available from the agent's next turn"
  }

  return (
    <StatusLine icon={<CheckCircle2 className="h-3.5 w-3.5 text-success" />}>
      {sentence}
    </StatusLine>
  )
}
