import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import {
  createRootRoute,
  createRoute,
  createRouter,
  Outlet,
  RouterProvider,
} from "@tanstack/react-router"
import { createRoot } from "react-dom/client"
import { Toaster } from "sonner"

import type { LLMPluginMarketplacePublic } from "@/client"
import AddMarketplace from "@/components/Admin/AddMarketplace"
import { MarketplaceRepositoryCard } from "@/components/Admin/MarketplaceRepositoryCard"
import "@/index.css"

// Only the production components and their providers. The browser tests
// intercept every API call; no login, database or git is involved.
const marketplace = {
  id: "mp-1",
  name: "Team plugins",
  url: "https://github.com/acme/team-plugins.git",
  git_branch: "main",
  ssh_key_id: null,
  type: "claude",
  status: "error",
  status_message: "Branch 'main' does not exist.",
  plugin_count: 0,
  last_sync_at: null,
  sync_commit_hash: null,
  description: null,
  owner_name: null,
  owner_email: null,
} as unknown as LLMPluginMarketplacePublic

function Host() {
  const show = new URLSearchParams(window.location.search).get("show")
  return show === "card" ? (
    <MarketplaceRepositoryCard
      marketplace={marketplace}
      marketplaceId={marketplace.id}
    />
  ) : (
    <AddMarketplace />
  )
}

const rootRoute = createRootRoute({
  component: () => (
    <>
      <Outlet />
      <Toaster />
    </>
  ),
})
const hostRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/",
  component: Host,
})
const router = createRouter({ routeTree: rootRoute.addChildren([hostRoute]) })
const queryClient = new QueryClient({
  defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
})
createRoot(document.getElementById("root")!).render(
  <QueryClientProvider client={queryClient}>
    <RouterProvider router={router} />
  </QueryClientProvider>,
)
