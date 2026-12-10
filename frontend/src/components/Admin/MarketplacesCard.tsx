import { useQuery } from "@tanstack/react-query"
import { Store } from "lucide-react"
import type { ReactNode } from "react"
import { type LLMPluginMarketplacePublic, LlmPluginsService } from "@/client"
import AddMarketplace from "@/components/Admin/AddMarketplace"
import { MarketplaceRow } from "@/components/Admin/MarketplaceRow"
import { CompactPager, useCompactPage } from "@/components/Common/CompactPager"
import { ListRowGroup } from "@/components/Common/ListRow"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Skeleton } from "@/components/ui/skeleton"

function MarketplaceList({
  marketplaces,
}: {
  marketplaces: readonly LLMPluginMarketplacePublic[]
}) {
  const { pageItems, pager } = useCompactPage(marketplaces)

  if (marketplaces.length === 0) {
    // One sentence, no button: the card header carries Add.
    return (
      <p className="py-8 text-center text-sm text-muted-foreground">
        No marketplaces yet — add one to sync plugins and skills from a
        repository.
      </p>
    )
  }

  return (
    <div>
      <ListRowGroup>
        {pageItems.map((marketplace) => (
          <MarketplaceRow key={marketplace.id} marketplace={marketplace} />
        ))}
      </ListRowGroup>
      <CompactPager {...pager} noun="marketplaces" />
    </div>
  )
}

function PendingRows() {
  return (
    <div className="space-y-2">
      {Array.from({ length: 5 }).map((_, index) => (
        <Skeleton key={index} className="h-10 w-full rounded-md" />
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
    body = <MarketplaceList marketplaces={marketplaces.data.data} />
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
