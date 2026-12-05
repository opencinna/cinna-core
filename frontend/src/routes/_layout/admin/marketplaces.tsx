import { useSuspenseQuery } from "@tanstack/react-query"
import { createFileRoute } from "@tanstack/react-router"
import { Suspense, useEffect } from "react"

import { LlmPluginsService } from "@/client"
import AddMarketplace from "@/components/Admin/AddMarketplace"
import { marketplaceColumns } from "@/components/Admin/marketplaceColumns"
import { DataTable } from "@/components/Common/DataTable"
import PendingItems from "@/components/Pending/PendingItems"
import { usePageHeader } from "@/routes/_layout"
import { APP_NAME } from "@/utils"

function getMarketplacesQueryOptions() {
  return {
    queryFn: () => LlmPluginsService.listMarketplaces({ includePublic: true }),
    queryKey: ["marketplaces"],
    // A sync runs server-side; follow it until no row is still syncing.
    refetchInterval: (query: {
      state: { data?: { data: { status?: string }[] } }
    }) =>
      query.state.data?.data.some((m) => m.status === "syncing") ? 3000 : false,
  }
}

export const Route = createFileRoute("/_layout/admin/marketplaces")({
  component: AdminMarketplaces,
  head: () => ({
    meta: [
      {
        title: `Addon Marketplaces - Admin - ${APP_NAME}`,
      },
    ],
  }),
})

function MarketplacesTableContent() {
  const { data: marketplaces } = useSuspenseQuery(getMarketplacesQueryOptions())

  return <DataTable columns={marketplaceColumns} data={marketplaces.data} />
}

function MarketplacesTable() {
  return (
    <Suspense fallback={<PendingItems />}>
      <MarketplacesTableContent />
    </Suspense>
  )
}

function AdminMarketplaces() {
  const { setHeaderContent } = usePageHeader()

  useEffect(() => {
    setHeaderContent(
      <>
        <div className="min-w-0">
          <h1 className="text-lg font-semibold truncate">Addon Marketplaces</h1>
          <p className="text-xs text-muted-foreground">
            Manage plugin and skill repositories and sync their entries
          </p>
        </div>
        <AddMarketplace />
      </>,
    )
    return () => setHeaderContent(null)
  }, [setHeaderContent])

  return (
    <div className="p-6 md:p-8 overflow-y-auto">
      <div className="mx-auto max-w-7xl">
        <MarketplacesTable />
      </div>
    </div>
  )
}
