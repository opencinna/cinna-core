import { FolderGit2, Loader2 } from "lucide-react"
import { useEffect, useRef } from "react"

import { Button } from "@/components/ui/button"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import useCustomToast from "@/hooks/useCustomToast"
import {
  type GitHubSignInFailure,
  useGitHubSignIn,
} from "@/hooks/useGitHubSignIn"
import { cn } from "@/lib/utils"

function idleSentence(
  failure: GitHubSignInFailure | null,
  reconnect: boolean,
): string {
  switch (failure?.kind) {
    case "denied":
      return "GitHub sign-in was declined."
    case "expired":
      return "Code expired."
    case "failed":
      return failure.message
    default:
      return reconnect
        ? "The GitHub sign-in expired."
        : "GitHub isn't connected."
  }
}

/**
 * S0: connect GitHub in place, wherever it turns out to be missing. The host
 * renders it while the status is not `connected`; once it is, the step's own
 * refetch of the status takes it away.
 */
export function GitHubSignInStep({ reconnect }: { reconnect: boolean }) {
  const signIn = useGitHubSignIn()
  const { flow, failure, isStarting, isCancelling } = signIn
  const { showSuccessToast, showErrorToast } = useCustomToast()

  // Start and Cancel replace the button that was clicked; focus goes to the
  // one that took its place.
  const startRef = useRef<HTMLButtonElement>(null)
  const openRef = useRef<HTMLAnchorElement>(null)
  const moveFocus = useRef(false)
  const pending = flow !== null
  const busy = isStarting || isCancelling

  useEffect(() => {
    if (busy || !moveFocus.current) return
    moveFocus.current = false
    const next = pending ? openRef.current : startRef.current
    next?.focus()
  }, [pending, busy])

  const copyCode = async () => {
    try {
      await navigator.clipboard.writeText(flow?.user_code ?? "")
      showSuccessToast("Code copied")
    } catch {
      // `navigator.clipboard` is undefined outside a secure context.
      showErrorToast("Failed to copy the code")
    }
  }

  return (
    // The host's width decides, not the window's: half a settings grid is
    // narrower at 1024 than a phone.
    <div className={cn("@container", pending && "rounded-md border p-3")}>
      <div className="flex flex-col gap-3 @md:flex-row @md:items-center">
        <div className="flex min-w-0 flex-1 items-start gap-2">
          <FolderGit2 className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />
          <div className="min-w-0 space-y-1 text-sm" aria-live="polite">
            {flow ? (
              <>
                <p>
                  Enter code{" "}
                  <Tooltip>
                    <TooltipTrigger asChild>
                      <button
                        type="button"
                        className="cursor-pointer rounded font-mono text-base font-semibold whitespace-nowrap hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
                        aria-label={`${flow.user_code}, copy the code`}
                        onClick={() => void copyCode()}
                      >
                        {flow.user_code}
                      </button>
                    </TooltipTrigger>
                    <TooltipContent side="top" className="text-xs">
                      Click to copy
                    </TooltipContent>
                  </Tooltip>{" "}
                  on GitHub. Only enter a code Cinna shows you.
                </p>
                <p className="flex items-start gap-1.5 text-xs text-muted-foreground">
                  <Loader2 className="mt-0.5 h-3 w-3 shrink-0 animate-spin" />
                  Waiting for you to approve in the browser…
                </p>
              </>
            ) : (
              <p className="break-words">{idleSentence(failure, reconnect)}</p>
            )}
          </div>
        </div>

        {flow ? (
          <div className="flex shrink-0 items-center gap-1">
            <Button size="sm" asChild>
              {/* A real link: a window opened after a request is blocked. */}
              <a
                ref={openRef}
                href={flow.verification_uri}
                target="_blank"
                rel="noopener noreferrer"
                onClick={() => void copyCode()}
              >
                Open GitHub
              </a>
            </Button>
            <Button
              variant="ghost"
              size="sm"
              disabled={isCancelling}
              onClick={() => {
                moveFocus.current = true
                signIn.cancel()
              }}
            >
              Cancel
            </Button>
          </div>
        ) : (
          <Button
            ref={startRef}
            size="sm"
            className="shrink-0 self-start @md:self-center"
            disabled={isStarting}
            onClick={() => {
              moveFocus.current = true
              signIn.start()
            }}
          >
            {isStarting ? (
              <>
                <Loader2 className="h-4 w-4 animate-spin" />
                Starting…
              </>
            ) : failure?.kind === "expired" ? (
              "Get a new code"
            ) : reconnect ? (
              "Reconnect GitHub"
            ) : (
              "Sign in to GitHub"
            )}
          </Button>
        )}
      </div>
    </div>
  )
}
