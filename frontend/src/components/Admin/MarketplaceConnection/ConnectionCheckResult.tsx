import { CircleAlert, CircleCheck } from "lucide-react"
import type { ReactNode } from "react"

import type { MarketplaceCheckFix, MarketplaceCheckProblem } from "@/client"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Button } from "@/components/ui/button"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import type { MarketplaceCheckOutcome } from "@/hooks/useMarketplaceCheck"
import { connectionOkMessage, problemCountLabel } from "./connectionValues"

interface ConnectionCheckResultProps {
  /** The outcome for the form's current values, or null (nothing shown). */
  outcome: MarketplaceCheckOutcome | null
  isChecking: boolean
  /** The selected key was generated in this dialog (S6). */
  newKeySelected: boolean
  /** Set `fix.field` to `fix.value` and re-check. */
  onApplyFix: (field: MarketplaceCheckFix["field"], value: string) => void
  onRecheck: () => void
}

/**
 * The check-result block of S5 / S8: one line per problem, at most one
 * control each. A passing check is one line saying what was read (the callers
 * do not also toast). Either way it goes when a checked value is edited.
 */
export function ConnectionCheckResult({
  outcome,
  isChecking,
  newKeySelected,
  onApplyFix,
  onRecheck,
}: ConnectionCheckResultProps) {
  if (!outcome) return null
  if ("error" in outcome) {
    return (
      <QueryErrorAlert
        compact
        error={outcome.error}
        fallback="The connection check didn't run"
        onRetry={isChecking ? undefined : onRecheck}
      />
    )
  }
  const { result } = outcome
  const problems = result.problems ?? []
  if (result.ok) {
    return (
      <output className="flex items-start gap-2 text-sm">
        <CircleCheck className="mt-0.5 h-4 w-4 shrink-0 text-success" />
        <span className="min-w-0 break-words">
          {connectionOkMessage(outcome.values, result)}
        </span>
      </output>
    )
  }
  if (problems.length === 0) return null

  return (
    <Alert>
      <CircleAlert />
      <AlertTitle>{problemCountLabel(problems.length)}</AlertTitle>
      <AlertDescription>
        <ul className="w-full space-y-2">
          {problems.map((problem, index) => (
            <ProblemLine
              // Problems carry no id; code + position is stable per result.
              key={`${problem.code}-${index}`}
              problem={problem}
              branches={result.branches ?? []}
              defaultBranch={result.default_branch || null}
              disabled={isChecking}
              newKeySelected={newKeySelected}
              onApplyFix={onApplyFix}
              onRecheck={onRecheck}
            />
          ))}
        </ul>
      </AlertDescription>
    </Alert>
  )
}

function ProblemLine({
  problem,
  branches,
  defaultBranch,
  disabled,
  newKeySelected,
  onApplyFix,
  onRecheck,
}: {
  problem: MarketplaceCheckProblem
  branches: string[]
  defaultBranch: string | null
  disabled: boolean
  newKeySelected: boolean
  onApplyFix: ConnectionCheckResultProps["onApplyFix"]
  onRecheck: () => void
}) {
  const keyNotAddedYet = problem.code === "auth_failed" && newKeySelected
  const message = keyNotAddedYet
    ? "The key is probably not added to the repository yet."
    : problem.message

  let control: ReactNode = null
  if (keyNotAddedYet) {
    control = (
      <Button
        type="button"
        variant="outline"
        size="sm"
        disabled={disabled}
        onClick={onRecheck}
      >
        Re-check
      </Button>
    )
  } else if (problem.code === "branch_not_found" && branches.length > 0) {
    control = (
      <BranchPicker
        branches={branches}
        defaultBranch={defaultBranch}
        disabled={disabled}
        onPick={(branch) => onApplyFix("git_branch", branch)}
      />
    )
  } else if (problem.fix) {
    const { field, value, label } = problem.fix
    control = (
      <Button
        type="button"
        variant="outline"
        size="sm"
        disabled={disabled}
        onClick={() => onApplyFix(field, value)}
      >
        {label}
      </Button>
    )
  }

  return (
    <li className="flex flex-wrap items-center justify-between gap-2">
      <span className="min-w-0 flex-1 basis-56 text-sm break-words">
        {message}
      </span>
      {control}
    </li>
  )
}

function BranchPicker({
  branches,
  defaultBranch,
  disabled,
  onPick,
}: {
  branches: string[]
  defaultBranch: string | null
  disabled: boolean
  onPick: (branch: string) => void
}) {
  const ordered =
    defaultBranch && branches.includes(defaultBranch)
      ? [defaultBranch, ...branches.filter((b) => b !== defaultBranch)]
      : branches
  return (
    <Select value="" onValueChange={onPick} disabled={disabled}>
      <SelectTrigger size="sm" className="w-40" aria-label="Pick a branch">
        <SelectValue placeholder="Pick a branch" />
      </SelectTrigger>
      <SelectContent>
        {ordered.map((branch) => (
          <SelectItem key={branch} value={branch}>
            {branch === defaultBranch ? `${branch} (default)` : branch}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}
