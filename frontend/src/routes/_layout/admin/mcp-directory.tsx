import { createFileRoute, redirect } from "@tanstack/react-router"

/**
 * Kept so bookmarks and doc links keep working: the page is now a card on
 * Server Configuration › Catalog. No guard here — the target's own
 * `beforeLoad` sends a logged-out user to /login and a non-superuser to /.
 */
export const Route = createFileRoute("/_layout/admin/mcp-directory")({
  beforeLoad: () => {
    throw redirect({ to: "/admin/server-configuration", hash: "catalog" })
  },
})
