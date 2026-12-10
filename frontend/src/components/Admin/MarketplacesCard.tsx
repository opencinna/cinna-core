import { useQuery } from "@tanstack/react-query"
import { Store } from "lucide-react"
import type { ReactNode } from "react"
import { LlmPluginsService } from "@/client"
import AddMarketplace from "@/components/Admin/AddMarketplace"
import { marketplaceColumns } from "@/components/Admin/marketplaceColumns"
import { DataTable } from "@/components/Common/DataTable"
import { EMBEDDED_PAGE_SIZE } from "@/components/Common/DataTablePagination"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Skeleton } from "@/components/ui/skeleton"

function PendingRows() {
  return (
    <div className="space-y-2">
      {Array.from({ length: 5 }).map((_, index) => (
        <Skeleton key={index} className="h-[48px] w-full" />
      ))}
    </div>
  )
}

/**
 * The repositories that feed plugins and skills. `useQuery`, not suspense: a
 * failed fetch is this card's error, not one that blanks the whole tab.
 */
export function MarketplacesCard() {
  const marketplaces = useQuery({
    // Nine mutations invalidate this key; keep it.
    queryKey: ["marketplaces"],
    queryFn: () => LlmPluginsService.listMarketplaces({ includePublic: true }),
    // A sync runs server-side; follow it until no row is still syncing. Radix
    // unmounts an inactive tab, so polling stops when the admin leaves it.
    refetchInterval: (query) =>
      query.state.data?.data.some((m) => m.status === "syncing") ? 3000 : false,
  })

  let body: ReactNode
  if (marketplaces.isError && marketplaces.data === undefined) {
    body = (
      <QueryErrorAlert
        error={marketplaces.error}
        fallback="Couldn't load addon marketplaces"
        onRetry={() => marketplaces.refetch()}
      />
    )
  } else if (marketplaces.data === undefined) {
    body = <PendingRows />
  } else {
    body = (
      <DataTable
        columns={marketplaceColumns}
        data={marketplaces.data.data}
        autoResetPageIndex={false}
        initialPageSize={EMBEDDED_PAGE_SIZE}
        emptyState="No marketplaces yet."
      />
    )
  }

  return (
    <Card>
      <CardHeader className="pb-3">
        <div className="flex items-center justify-between gap-2">
          <CardTitle className="flex items-center gap-2 min-w-0">
            <Store className="h-5 w-5" />
            Addon Marketplaces
          </CardTitle>
          <AddMarketplace />
        </div>
        <CardDescription>
          Plugin and skill repositories this server syncs and users install
          addons from.
        </CardDescription>
      </CardHeader>
      <CardContent>{body}</CardContent>
    </Card>
  )
}
