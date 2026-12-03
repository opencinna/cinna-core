import { SlidersHorizontal } from "lucide-react"

import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { cn } from "@/lib/utils"

/** "Everything" in every facet. */
export const ALL = "all"

export interface FilterFacet {
  key: string
  label: string
  value: string
  options: ReadonlyArray<{ value: string; label: string }>
  onChange: (next: string) => void
  /** A long option list scrolls inside its submenu. */
  scroll?: boolean
}

/**
 * The Logs tab's one `Filters` control (§2 Page toolbar): a menu of facets,
 * each a submenu holding one radio group with "All" first. The active facet
 * rides on the trigger — `Filters · Failed` for one, `Filters · 2` for more —
 * so a short list always says why it is short.
 *
 * Built from the same primitives as `Common/FilterMenu` rather than by
 * generalising it: that menu holds two flat radio groups, and five facets
 * flat would be a menu taller than the viewport.
 */
export function AgentEnvLogFilterMenu({ facets }: { facets: FilterFacet[] }) {
  const active = facets.filter((facet) => facet.value !== ALL)
  const triggerLabel =
    active.length === 0
      ? null
      : active.length === 1
        ? (active[0]?.options.find((o) => o.value === active[0]?.value)
            ?.label ?? active[0]?.value)
        : String(active.length)

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button variant="outline" size="sm" className="gap-1.5">
          <SlidersHorizontal className="h-3.5 w-3.5" />
          Filters
          {triggerLabel && (
            <>
              <span aria-hidden className="text-muted-foreground">
                ·
              </span>
              <span className="font-normal">{triggerLabel}</span>
            </>
          )}
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="w-56">
        {facets.map((facet) => {
          const current = facet.options.find((o) => o.value === facet.value)
          return (
            <DropdownMenuSub key={facet.key}>
              <DropdownMenuSubTrigger>
                <span className="flex-1">{facet.label}</span>
                {facet.value !== ALL && current && (
                  <span className="max-w-24 truncate text-xs text-muted-foreground">
                    {current.label}
                  </span>
                )}
              </DropdownMenuSubTrigger>
              <DropdownMenuSubContent
                className={cn(
                  "w-52",
                  facet.scroll && "max-h-[50vh] overflow-y-auto pr-2",
                )}
              >
                <DropdownMenuRadioGroup
                  value={facet.value}
                  onValueChange={facet.onChange}
                >
                  <DropdownMenuRadioItem value={ALL}>All</DropdownMenuRadioItem>
                  <DropdownMenuSeparator />
                  {facet.options.map((option) => (
                    <DropdownMenuRadioItem
                      key={option.value}
                      value={option.value}
                    >
                      {option.label}
                    </DropdownMenuRadioItem>
                  ))}
                </DropdownMenuRadioGroup>
              </DropdownMenuSubContent>
            </DropdownMenuSub>
          )
        })}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
