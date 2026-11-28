import { PackageCheck } from "lucide-react"
import { Fragment } from "react"

import type { AdminVersionFacetsPublic } from "@/client"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import type { AdminEnvFilters } from "./AdminEnvFiltersBar"

/**
 * The radio value for "no filter". Facet values are version strings or the
 * literal "unknown", so this cannot collide with one.
 */
const ALL = "__all__"

type VersionKey = "imageVersion" | "opencodeVersion" | "claudeCodeVersion"

/** The three version families, in menu order, with their trigger prefix. */
const FAMILIES: {
  key: VersionKey
  label: string
  facet: keyof AdminVersionFacetsPublic
}[] = [
  { key: "imageVersion", label: "Image", facet: "image_versions" },
  { key: "opencodeVersion", label: "OpenCode", facet: "opencode_versions" },
  {
    key: "claudeCodeVersion",
    label: "Claude Code",
    facet: "claude_code_versions",
  },
]

const STATE_OPTIONS = [
  { value: ALL, label: "All" },
  { value: "current", label: "Current" },
  { value: "outdated", label: "Outdated" },
] as const

function stateValue(versionsCurrent: boolean | null): string {
  if (versionsCurrent === null) return ALL
  return versionsCurrent ? "current" : "outdated"
}

interface AdminEnvVersionsMenuProps {
  /** Distinct values over the whole fleet, so an option never vanishes under its own filter. */
  facets: AdminVersionFacetsPublic | undefined
  filters: AdminEnvFilters
  onFiltersChange: (next: AdminEnvFilters) => void
}

/**
 * The version facets of the admin environments toolbar as one control (§2
 * Page toolbars): state plus image / OpenCode / Claude Code version.
 *
 * Built on `Common/FilterMenu`'s skeleton and class names rather than on the
 * component itself: `FilterMenu` takes two groups and an icon per option, and
 * a version string has no glyph. Extraction waits for a second consumer.
 */
export function AdminEnvVersionsMenu({
  facets,
  filters,
  onFiltersChange,
}: AdminEnvVersionsMenuProps) {
  const activeLabels = [
    filters.versionsCurrent !== null &&
      (filters.versionsCurrent ? "Current" : "Outdated"),
    ...FAMILIES.map(
      ({ key, label }) => filters[key] !== null && `${label} ${filters[key]}`,
    ),
  ].filter((label): label is string => !!label)

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          variant="outline"
          size="sm"
          className="h-8 max-w-[22rem] gap-1.5 text-xs"
        >
          <PackageCheck className="h-3.5 w-3.5 shrink-0" />
          {/* The active subsets ride on the trigger, as on `FilterMenu`, so a
              narrowed table always says why it is short. */}
          <span className="truncate">
            Versions
            {activeLabels.map((label) => (
              <span key={label}>
                <span aria-hidden className="text-muted-foreground">
                  {" · "}
                </span>
                <span className="font-normal">{label}</span>
              </span>
            ))}
          </span>
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align="start"
        className="w-56 max-h-[60vh] overflow-y-auto pr-2"
      >
        <DropdownMenuLabel>State</DropdownMenuLabel>
        <DropdownMenuRadioGroup
          value={stateValue(filters.versionsCurrent)}
          onValueChange={(next) =>
            onFiltersChange({
              ...filters,
              versionsCurrent: next === ALL ? null : next === "current",
            })
          }
        >
          {STATE_OPTIONS.map((option) => (
            <DropdownMenuRadioItem key={option.value} value={option.value}>
              {option.label}
            </DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>

        {FAMILIES.map(({ key, label, facet }) => (
          <Fragment key={key}>
            <DropdownMenuSeparator />
            <DropdownMenuLabel>{label}</DropdownMenuLabel>
            <DropdownMenuRadioGroup
              value={filters[key] ?? ALL}
              onValueChange={(next) =>
                onFiltersChange({
                  ...filters,
                  // Sent verbatim, "unknown" included: the API matches it to
                  // environments whose version was never recorded.
                  [key]: next === ALL ? null : next,
                })
              }
            >
              <DropdownMenuRadioItem value={ALL}>All</DropdownMenuRadioItem>
              {(facets?.[facet] ?? []).map((value) => (
                <DropdownMenuRadioItem
                  key={value}
                  value={value}
                  className={value === "unknown" ? undefined : "font-mono"}
                >
                  {value}
                </DropdownMenuRadioItem>
              ))}
            </DropdownMenuRadioGroup>
          </Fragment>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
