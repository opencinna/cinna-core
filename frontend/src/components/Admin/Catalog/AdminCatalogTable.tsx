import { useQuery } from "@tanstack/react-query"
import { Link, useNavigate } from "@tanstack/react-router"
import { type ReactNode, useMemo, useRef, useState } from "react"

import { type CatalogItem, CatalogService } from "@/client"
import { CatalogKindTabs } from "@/components/Catalog/CatalogKindTabs"
import { useCatalogItemActions } from "@/components/Catalog/useCatalogItemActions"
import { DataTable } from "@/components/Common/DataTable"
import { EMBEDDED_PAGE_SIZE } from "@/components/Common/DataTablePagination"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import {
  TableEmptyBlock,
  TableSearchInput,
} from "@/components/Common/TableSearchInput"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import {
  type CatalogKindParam,
  catalogDetailTarget,
  catalogItemsQueryKey,
  matchesCatalogKind,
} from "@/utils/catalogItems"
import { adminCatalogColumns } from "./adminCatalogColumns"

function matchesQuery(item: CatalogItem, q: string): boolean {
  if (!q) return true
  const haystack = [
    item.display_name,
    item.name,
    item.id,
    ...(item.maintainers ?? []).map((m) => m.display_name),
  ]
  return haystack.some((s) => (s || "").toLowerCase().includes(q))
}

/**
 * The Catalog entries card's body: every item in the catalog (`scope=all`),
 * filtered by kind and a client-side search, with the People dialog, the delete confirm and the
 * delist confirm owned here so a row's menu item only sets a target.
 */
export function AdminCatalogTable() {
  const navigate = useNavigate()
  const [kind, setKind] = useState<CatalogKindParam>("all")
  const [query, setQuery] = useState("")
  const searchRef = useRef<HTMLInputElement>(null)
  const actions = useCatalogItemActions()

  const itemsQuery = useQuery({
    queryKey: catalogItemsQueryKey("all"),
    queryFn: () => CatalogService.listCatalogItems({ scope: "all" }),
  })

  const q = query.trim().toLowerCase()
  const rows = useMemo(
    () =>
      (itemsQuery.data?.data ?? []).filter(
        (item) => matchesCatalogKind(item, kind) && matchesQuery(item, q),
      ),
    [itemsQuery.data, kind, q],
  )

  const { pendingLabel, openPeople, setListed, openDelete } = actions
  const columns = useMemo(
    () =>
      adminCatalogColumns({
        onOpen: (item) => navigate(catalogDetailTarget(item)),
        onPeople: openPeople,
        onSetListed: setListed,
        onDelete: openDelete,
        pendingLabel,
      }),
    [navigate, openPeople, setListed, openDelete, pendingLabel],
  )

  const toolbar = (
    <div className="flex flex-wrap items-center justify-between gap-3">
      <CatalogKindTabs value={kind} onChange={setKind} />
      <TableSearchInput
        ref={searchRef}
        value={query}
        onChange={setQuery}
        onClear={() => {
          setQuery("")
          searchRef.current?.focus()
        }}
        ariaLabel="Search by name, id or maintainer"
      />
    </div>
  )

  let body: ReactNode
  if (itemsQuery.isError && itemsQuery.data === undefined) {
    body = (
      <QueryErrorAlert
        error={itemsQuery.error}
        fallback="Couldn't load the catalog"
        onRetry={() => itemsQuery.refetch()}
      />
    )
  } else if (itemsQuery.data === undefined) {
    body = (
      <div className="space-y-2">
        {Array.from({ length: 5 }, (_, i) => (
          <Skeleton key={i} className="h-[48px] w-full rounded-md" />
        ))}
      </div>
    )
  } else if (itemsQuery.data.data.length === 0) {
    // In place of the table rather than inside it: a header row over nothing
    // reads as a table that failed to fill. No border: it sits in a card.
    body = (
      <div className="flex flex-col items-center justify-center py-8 text-center">
        <p className="max-w-md text-sm text-muted-foreground">
          Nothing is in the catalog yet. Agents and skills appear here when
          someone shares them.{" "}
          <Link to="/catalog" className="text-primary hover:underline">
            Open the catalog
          </Link>
        </p>
      </div>
    )
  } else {
    body = (
      <DataTable
        columns={columns}
        data={rows}
        getRowId={(item) => item.uuid}
        // The one table among the Catalog tab's cards, so it opens short.
        initialPageSize={EMBEDDED_PAGE_SIZE}
        emptyState={
          <TableEmptyBlock text="No items match.">
            <Button
              variant="link"
              size="sm"
              onClick={() => {
                setQuery("")
                setKind("all")
              }}
            >
              Clear filters
            </Button>
          </TableEmptyBlock>
        }
      />
    )
  }

  return (
    <div className="space-y-4">
      {toolbar}
      {body}
      {actions.dialogs}
    </div>
  )
}
