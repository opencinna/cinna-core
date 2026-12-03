import { createFileRoute, redirect, useNavigate } from "@tanstack/react-router"
import { useCallback, useEffect, useState } from "react"

import { AgentEnvLogsTab } from "@/components/Admin/AgentEnvLogs/AgentEnvLogsTab"
import { EnvironmentsTab } from "@/components/Admin/Environments/EnvironmentsTab"
import { HashTabs, type TabConfig } from "@/components/Common/HashTabs"
import type { OperationScope } from "@/components/Environments/AuditLog/OperationFacts"
import useAuth, { isLoggedIn } from "@/hooks/useAuth"
import { usePageHeader } from "@/routes/_layout"
import { APP_NAME } from "@/utils"

/**
 * The Logs tab's scope. Both are filter state, not a hand-off marker: they
 * stay in the URL, so a refresh or a copied link keeps the narrowed list.
 */
type AgentEnvsSearch = {
  env?: string
  batch?: string
}

const UUID_SHAPE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

const uuidParam = (value: unknown): string | undefined =>
  typeof value === "string" && UUID_SHAPE.test(value) ? value : undefined

type TabValue = "environments" | "logs"

const HEADER_DESCRIPTION: Record<TabValue, string> = {
  environments: "Rebuild environments after system updates",
  logs: "Every operation on every environment, newest first",
}

export const Route = createFileRoute("/_layout/admin/agent-envs")({
  component: AdminAgentEnvs,
  validateSearch: (search: Record<string, unknown>): AgentEnvsSearch => ({
    env: uuidParam(search.env),
    batch: uuidParam(search.batch),
  }),
  head: () => ({
    meta: [
      {
        title: `Agent Environments - Admin - ${APP_NAME}`,
      },
    ],
  }),
  beforeLoad: async ({ context }) => {
    if (!isLoggedIn()) {
      throw redirect({ to: "/login" })
    }
    // context.user is available after the _layout auth guard
    const user = (context as any)?.user
    if (user && !user.is_superuser) {
      throw redirect({ to: "/" })
    }
  },
})

function AdminAgentEnvs() {
  const { setHeaderContent } = usePageHeader()
  const { user } = useAuth()
  const search = Route.useSearch()
  const navigate = useNavigate()

  // `HashTabs` owns which tab is showing; this mirror is for what lives
  // outside the `Tabs` tree (the header description) and for gating each
  // tab's queries. Seeded from the hash so a deep link to `#logs` does not
  // render one frame as the Environments tab.
  const [tab, setTab] = useState<TabValue>(() =>
    window.location.hash.slice(1) === "logs" ? "logs" : "environments",
  )
  const handleTabChange = useCallback(
    (value: string) => setTab(value as TabValue),
    [],
  )

  // The scope changes through the URL. This navigate states the whole
  // location, so the hash `HashTabs` wrote must be carried along or the admin
  // is dropped back on the first tab (as `admin/ai-credentials.tsx`).
  const handleScopeChange = useCallback(
    (scope: OperationScope) => {
      void navigate({
        to: "/admin/agent-envs",
        search: { env: scope.env, batch: scope.batch },
        hash: window.location.hash.slice(1) || "logs",
      })
    },
    [navigate],
  )

  useEffect(() => {
    setHeaderContent(
      <div className="min-w-0">
        <h1 className="text-lg font-semibold truncate">Agent Environments</h1>
        <p className="text-xs text-muted-foreground">
          {HEADER_DESCRIPTION[tab]}
        </p>
      </div>,
    )
    return () => setHeaderContent(null)
  }, [setHeaderContent, tab])

  // Guard: non-superuser who made it past beforeLoad (race condition edge case)
  if (user && !user.is_superuser) {
    return (
      <div className="p-6 text-center text-muted-foreground">
        You do not have permission to view this page.
      </div>
    )
  }

  const tabs: TabConfig[] = [
    {
      value: "environments",
      title: "Environments",
      content: <EnvironmentsTab active={tab === "environments"} />,
    },
    {
      value: "logs",
      title: "Logs",
      content: (
        <AgentEnvLogsTab
          active={tab === "logs"}
          env={search.env}
          batch={search.batch}
          onScopeChange={handleScopeChange}
        />
      ),
    },
  ]

  return (
    <div className="p-6 md:p-8 overflow-y-auto">
      <div className="mx-auto max-w-7xl space-y-4">
        <HashTabs tabs={tabs} onTabChange={handleTabChange} />
      </div>
    </div>
  )
}
