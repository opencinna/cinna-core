import { Badge } from "@/components/ui/badge"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { cn } from "@/lib/utils"
import { hasOAuthProblem, oauthStatusCopy } from "./oauthStatusCopy"

interface OAuthStatusBadgeProps {
  /** ``CredentialPublic.oauth_status`` — or any string the server sends. */
  status: string | null | undefined
  className?: string
}

/**
 * The one badge an OAuth credential's authorization state gets on a list row
 * (the credentials grid, the agent's Credentials tab), modelled on
 * ``AgentApiKeyStatusBadge``.
 *
 * Renders **nothing** for ``ready``, null or an unknown value: the absence of a
 * problem is not a chip (§2 Absent facts). "Not connected" and "Reconnect
 * required" are the solid warning pair; "App disabled" is the destructive
 * variant. The tooltip says what to do. ``h-5`` so a badged line is not taller.
 */
export function OAuthStatusBadge({ status, className }: OAuthStatusBadgeProps) {
  const copy = oauthStatusCopy(status)
  if (!copy || !hasOAuthProblem(status)) return null

  const badge =
    copy.tone === "error" ? (
      <Badge variant="destructive" className={cn("h-5", className)}>
        {copy.label}
      </Badge>
    ) : (
      <Badge
        className={cn(
          "h-5 border-transparent bg-warning text-warning-foreground",
          className,
        )}
      >
        {copy.label}
      </Badge>
    )

  return (
    <Tooltip>
      <TooltipTrigger asChild>{badge}</TooltipTrigger>
      <TooltipContent side="top" className="max-w-xs text-xs">
        {copy.sentence}
      </TooltipContent>
    </Tooltip>
  )
}
