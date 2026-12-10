import { Check, ChevronDown, Search } from "lucide-react"
import { useEffect, useId, useMemo, useRef, useState } from "react"

import type { CatalogItem } from "@/client"
import { Badge } from "@/components/ui/badge"
import { Input } from "@/components/ui/input"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"
import { cn } from "@/lib/utils"
import { filterBundles } from "./autoInstallPickerFilter"

interface AutoInstallBundlePickerProps {
  bundles: CatalogItem[]
  /** Selected bundle uuid, or "" for none. */
  value: string
  onChange: (uuid: string) => void
  disabled?: boolean
}

/**
 * One-of-n bundle field: a `Select`-shaped trigger over a `Popover` holding a
 * search box and the candidate list (§2 "Choosing one entity in a form", after
 * `Common/AgentSelectorDialog`'s single-select field). A Popover, not a Dialog,
 * because it lives inside the add dialog. The list is a listbox driven from
 * the search box (arrows move, Enter picks) so focus never leaves the input.
 */
export function AutoInstallBundlePicker({
  bundles,
  value,
  onChange,
  disabled = false,
}: AutoInstallBundlePickerProps) {
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState("")
  const [active, setActive] = useState(0)
  const listId = useId()
  const listRef = useRef<HTMLDivElement>(null)

  const filtered = useMemo(
    () => filterBundles(bundles, query),
    [bundles, query],
  )
  const selected = bundles.find((b) => b.uuid === value)
  // A refetch can shrink the list while open; never point past its end.
  const activeIdx = Math.max(0, Math.min(active, filtered.length - 1))

  useEffect(() => {
    if (open) {
      setQuery("")
      setActive(0)
    }
  }, [open])

  // Typing changes the result set; the highlight goes back to the first hit.
  // biome-ignore lint/correctness/useExhaustiveDependencies: reset on query change only
  useEffect(() => setActive(0), [query])

  useEffect(() => {
    listRef.current
      ?.querySelector<HTMLElement>(`[data-index="${activeIdx}"]`)
      ?.scrollIntoView({ block: "nearest" })
  }, [activeIdx])

  const pick = (uuid: string) => {
    onChange(uuid)
    setOpen(false)
  }

  const onKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "ArrowDown") {
      e.preventDefault()
      setActive(Math.max(0, Math.min(activeIdx + 1, filtered.length - 1)))
    } else if (e.key === "ArrowUp") {
      e.preventDefault()
      setActive(Math.max(activeIdx - 1, 0))
    } else if (e.key === "Enter") {
      e.preventDefault()
      const hit = filtered[activeIdx]
      if (hit) pick(hit.uuid)
    }
  }

  return (
    // modal: the add dialog's scroll lock otherwise swallows wheel events over
    // the portaled list; a modal popover stacks its own lock that allows them.
    <Popover modal open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          disabled={disabled}
          className={cn(
            "flex min-h-9 w-full items-center justify-between gap-2 rounded-md border border-input",
            "bg-transparent px-3 py-1.5 text-sm shadow-xs outline-none transition-[color,box-shadow]",
            "focus-visible:border-ring focus-visible:ring-ring/50 focus-visible:ring-[3px]",
            "disabled:cursor-not-allowed disabled:opacity-50 dark:bg-input/30 dark:hover:bg-input/50",
          )}
        >
          {selected ? (
            <span className="truncate">{selected.display_name}</span>
          ) : (
            <span className="text-muted-foreground">Select a bundle</span>
          )}
          <ChevronDown className="h-4 w-4 shrink-0 text-muted-foreground" />
        </button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className="w-(--radix-popover-trigger-width) space-y-2 p-2"
      >
        <div className="relative">
          <Search className="absolute left-2.5 top-2.5 h-4 w-4 text-muted-foreground" />
          <Input
            placeholder="Search bundles..."
            aria-label="Search bundles"
            role="combobox"
            aria-autocomplete="list"
            aria-expanded
            aria-controls={listId}
            aria-activedescendant={
              filtered[activeIdx] ? `${listId}-${activeIdx}` : undefined
            }
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={onKeyDown}
            className="pl-9"
          />
        </div>
        <div
          ref={listRef}
          id={listId}
          role="listbox"
          aria-label="Bundles"
          className="max-h-[240px] overflow-y-auto pr-2"
        >
          {filtered.map((c, i) => (
            // Keyboard lives on the search box (aria-activedescendant); the
            // options only take pointer clicks.
            // biome-ignore lint/a11y/useKeyWithClickEvents lint/a11y/useFocusableInteractive: see above
            <div
              key={c.uuid}
              id={`${listId}-${i}`}
              role="option"
              aria-selected={c.uuid === value}
              data-index={i}
              className={cn(
                "flex cursor-pointer items-center gap-2 rounded-sm px-2 py-1.5 text-sm",
                i === activeIdx && "bg-muted",
              )}
              onMouseMove={() => setActive(i)}
              onClick={() => pick(c.uuid)}
            >
              <span className="truncate">{c.display_name}</span>
              {c.publisher?.display_name && (
                <span className="truncate text-xs text-muted-foreground">
                  {c.publisher.display_name}
                </span>
              )}
              <Badge variant="outline" className="shrink-0">
                {c.visibility}
              </Badge>
              {!c.is_listed && (
                <span className="shrink-0 text-xs text-muted-foreground">
                  Delisted
                </span>
              )}
              {c.uuid === value && (
                <Check className="ml-auto h-4 w-4 shrink-0" />
              )}
            </div>
          ))}
        </div>
        {filtered.length === 0 && (
          <p className="py-2 text-sm text-muted-foreground">
            No bundles match your search
          </p>
        )}
      </PopoverContent>
    </Popover>
  )
}
