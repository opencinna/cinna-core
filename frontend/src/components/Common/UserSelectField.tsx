import { useQuery } from "@tanstack/react-query"
import { Check, ChevronDown, Loader2 } from "lucide-react"
import { useEffect, useId, useState } from "react"

import { UsersService } from "@/client"
import { Input } from "@/components/ui/input"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"
import { cn } from "@/lib/utils"

export interface UserSelectValue {
  userId: string
  /** Name, else email — what the trigger shows. */
  label: string
}

interface UserSelectFieldProps {
  value: UserSelectValue | null
  onChange: (value: UserSelectValue) => void
  placeholder?: string
  /** Include the current user in results (self-issue, self-grant). */
  includeSelf?: boolean
  /** Users that may not be picked (already granted). */
  excludeUserIds?: string[]
  disabled?: boolean
  /** Associates an external `<Label htmlFor>` with the trigger. */
  id?: string
  /**
   * People to offer before any search (a message draft's candidates), under a
   * "Suggested" heading; search results follow without repeating them.
   */
  suggestions?: { id: string; name: string; email: string }[]
}

interface PersonOption {
  id: string
  label: string
  email: string
  /** The email is shown beside the label only when the label is a name. */
  named: boolean
}

const MIN_QUERY_LENGTH = 2

/**
 * One person as a **form field** (§2 "Choosing one entity in a form"): a
 * `Select`-shaped trigger carrying the chosen person, over a `Popover` that
 * holds the search and returns one value. The trigger is how it is changed;
 * there is no chip with an `X` and no search box left open under the value.
 *
 * `UserAllowlistPicker` is the multi-select sibling (a set of people, as
 * chips); a one-person field must not use it — a second pick silently
 * replaces the first while the UI reads as "add another".
 *
 * Search is the same server-side `GET /users/search` the allowlist uses.
 */
export function UserSelectField({
  value,
  onChange,
  placeholder = "Pick a person",
  includeSelf = false,
  excludeUserIds,
  disabled = false,
  id,
  suggestions,
}: UserSelectFieldProps) {
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState("")
  const trimmed = query.trim()
  const listId = useId()

  const [debounced, setDebounced] = useState(trimmed)
  useEffect(() => {
    const handle = setTimeout(() => setDebounced(trimmed), 250)
    return () => clearTimeout(handle)
  }, [trimmed])

  const { data, isFetching, isError } = useQuery({
    queryKey: ["user-search", debounced, includeSelf],
    queryFn: () =>
      UsersService.searchUsers({ q: debounced, limit: 10, includeSelf }),
    enabled: open && debounced.length >= MIN_QUERY_LENGTH,
    staleTime: 30000,
  })

  const excluded = new Set(excludeUserIds ?? [])
  const suggested: PersonOption[] = (suggestions ?? [])
    .filter((p) => !excluded.has(p.id))
    .map((p) => ({
      id: p.id,
      label: p.name || p.email,
      email: p.email,
      named: !!p.name,
    }))
  const suggestedIds = new Set(suggested.map((p) => p.id))
  const results: PersonOption[] = (data?.data ?? [])
    .filter((u) => !excluded.has(u.id) && !suggestedIds.has(u.id))
    .map((u) => ({
      id: u.id,
      label: u.full_name || u.email,
      email: u.email,
      named: !!u.full_name,
    }))

  const pick = (person: PersonOption) => {
    onChange({ userId: person.id, label: person.label })
    setOpen(false)
    setQuery("")
  }
  const isLoading =
    trimmed !== debounced ||
    isFetching ||
    (debounced.length >= MIN_QUERY_LENGTH && data === undefined && !isError)

  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        setOpen(next)
        if (!next) setQuery("")
      }}
    >
      <PopoverTrigger asChild>
        <button
          id={id}
          type="button"
          disabled={disabled}
          className={cn(
            "flex min-h-9 w-full items-center justify-between gap-2 rounded-md border border-input",
            "bg-transparent px-3 py-1.5 text-left text-sm shadow-xs outline-none transition-[color,box-shadow]",
            "focus-visible:border-ring focus-visible:ring-ring/50 focus-visible:ring-[3px]",
            "disabled:cursor-not-allowed disabled:opacity-50 dark:bg-input/30 dark:hover:bg-input/50",
          )}
        >
          <span className={cn("truncate", !value && "text-muted-foreground")}>
            {value ? value.label : placeholder}
          </span>
          <ChevronDown className="h-4 w-4 shrink-0 text-muted-foreground" />
        </button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className="w-(--radix-popover-trigger-width) p-2"
      >
        <Input
          autoFocus
          placeholder="Search by name or email..."
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          aria-controls={listId}
        />
        <div id={listId} className="mt-2 space-y-2">
          {suggested.length > 0 && (
            <div>
              <p className="px-1 pb-1 text-xs font-medium text-muted-foreground">
                Suggested
              </p>
              <PersonList
                label="Suggested people"
                people={suggested}
                selectedId={value?.userId}
                onPick={pick}
              />
            </div>
          )}
          {trimmed.length < MIN_QUERY_LENGTH ? (
            <p className="px-1 py-1 text-xs text-muted-foreground">
              Type at least {MIN_QUERY_LENGTH} characters
              {suggested.length > 0 ? " to search everyone." : "."}
            </p>
          ) : isLoading ? (
            <div className="flex items-center gap-2 px-1 py-1 text-xs text-muted-foreground">
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
              Searching...
            </div>
          ) : isError ? (
            <p className="px-1 py-1 text-xs text-destructive" role="alert">
              Couldn't search users. Try again.
            </p>
          ) : results.length === 0 ? (
            // Hits already shown under "Suggested" are matches, not a miss.
            (data?.data ?? []).some((u) => suggestedIds.has(u.id)) ? null : (
              <p className="px-1 py-1 text-xs text-muted-foreground">
                No matching users.
              </p>
            )
          ) : (
            <PersonList
              label="People"
              people={results}
              selectedId={value?.userId}
              onPick={pick}
            />
          )}
        </div>
      </PopoverContent>
    </Popover>
  )
}

function PersonList({
  label,
  people,
  selectedId,
  onPick,
}: {
  label: string
  people: PersonOption[]
  selectedId?: string
  onPick: (person: PersonOption) => void
}) {
  return (
    <div
      role="radiogroup"
      aria-label={label}
      className="max-h-60 divide-y overflow-y-auto pr-2"
    >
      {people.map((person) => {
        const selected = selectedId === person.id
        return (
          // biome-ignore lint/a11y/useSemanticElements: a result row carries a name and an email line; a native radio input cannot, and §2 Choice-control ARIA asks for role="radio" on hand-rolled one-of-n options.
          <button
            key={person.id}
            type="button"
            role="radio"
            aria-checked={selected}
            className={cn(
              "flex w-full items-center gap-2 px-2 py-2 text-left text-sm transition-colors hover:bg-muted",
              selected && "font-medium",
            )}
            onClick={() => onPick(person)}
          >
            <Check
              className={cn(
                "h-3.5 w-3.5 shrink-0",
                selected ? "opacity-100" : "opacity-0",
              )}
            />
            <span className="truncate">{person.label}</span>
            {person.named && (
              <span className="truncate text-xs text-muted-foreground">
                {person.email}
              </span>
            )}
          </button>
        )
      })}
    </div>
  )
}
