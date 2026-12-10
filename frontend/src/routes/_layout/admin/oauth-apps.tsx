import { createFileRoute, redirect } from "@tanstack/react-router"

/**
 * Kept so bookmarks and doc links keep working: the page is now a card on
 * Server Configuration › Credentials. No guard here — the target's own
 * `beforeLoad` sends a logged-out user to /login and a non-superuser to /.
 */
export const Route = createFileRoute("/_layout/admin/oauth-apps")({
  beforeLoad: () => {
    throw redirect({ to: "/admin/server-configuration", hash: "credentials" })
  },
})
