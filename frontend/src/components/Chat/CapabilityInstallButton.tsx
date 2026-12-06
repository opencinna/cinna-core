import { ChevronDown } from "lucide-react"

import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { LoadingButton } from "@/components/ui/loading-button"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"

interface CapabilityInstallButtonProps {
  /** Server-computed; the chevron renders only when true (UI spec S2). */
  canRememberSource: boolean
  sourceName: string
  /** A write of this card is in flight. */
  disabled: boolean
  /** This button's own write is in flight. */
  loading: boolean
  /** Keyed by the proposal's action (UI spec S1): "Install", "Connect", … */
  label: string
  pendingLabel: string
  onInstall: (remember?: "agent" | "user") => void
}

/**
 * S2 — the card's primary action (Install, Connect, Use in this chat, …),
 * and when the source qualifies, an attached menu that installs and stops
 * asking for this source. Each item installs at once; no dialog.
 */
export function CapabilityInstallButton({
  canRememberSource,
  sourceName,
  disabled,
  loading,
  label,
  pendingLabel,
  onInstall,
}: CapabilityInstallButtonProps) {
  const install = (
    <LoadingButton
      size="sm"
      loading={loading}
      disabled={disabled}
      className={canRememberSource ? "rounded-r-none" : undefined}
      onClick={() => onInstall()}
    >
      {loading ? pendingLabel : label}
    </LoadingButton>
  )
  if (!canRememberSource) return install

  return (
    <div className="flex items-center">
      {install}
      <DropdownMenu>
        <Tooltip>
          <TooltipTrigger asChild>
            <DropdownMenuTrigger asChild>
              <Button
                size="icon"
                className="h-8 w-8 rounded-l-none border-l border-primary-foreground/20"
                disabled={disabled}
                aria-label="More install options"
              >
                <ChevronDown className="h-4 w-4" />
              </Button>
            </DropdownMenuTrigger>
          </TooltipTrigger>
          <TooltipContent side="top" className="text-xs">
            More install options
          </TooltipContent>
        </Tooltip>
        <DropdownMenuContent align="start">
          <DropdownMenuLabel className="max-w-[16rem] whitespace-normal break-words">
            Always install from {sourceName}
          </DropdownMenuLabel>
          <DropdownMenuItem onSelect={() => onInstall("agent")}>
            For this agent
          </DropdownMenuItem>
          <DropdownMenuItem onSelect={() => onInstall("user")}>
            For all my agents
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
    </div>
  )
}
