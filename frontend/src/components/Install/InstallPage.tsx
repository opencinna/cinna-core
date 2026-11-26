/**
 * InstallPage — single-screen replacement for the legacy InstallWizard.
 *
 * Layout:
 *   - Left column (lg+): sticky :class:`InstallAgentHeaderCard`.
 *   - Right column: the agent's Details card (what it does, read before
 *     choosing credentials), then :class:`InstallSetupForm` (service
 *     credential accordion, AI section, primary Install button).
 *   - On `md` and below the columns stack with the header on top.
 *
 * Uses :func:`useInstallContext` for the per-user install context
 * (auto-prefill suggestions + publisher AI summaries).
 */
import type { CatalogInstallContext } from "@/client"
import { AgentDetailsCard } from "@/components/AgentDetails/AgentDetailsCard"
import { useCatalogItemDetails } from "@/components/AgentDetails/useAgentDetails"

import { InstallAgentHeaderCard } from "./InstallAgentHeaderCard"
import { InstallSetupForm } from "./InstallSetupForm"

interface InstallPageProps {
  context: CatalogInstallContext
}

export function InstallPage({ context }: InstallPageProps) {
  const details = useCatalogItemDetails(context.bundle.bundle_uuid)

  return (
    <div className="grid items-start gap-6 lg:grid-cols-[minmax(280px,360px)_1fr]">
      <div className="lg:order-1">
        <InstallAgentHeaderCard
          entry={context.bundle}
          serviceSpecs={context.service_specs}
        />
      </div>
      <div className="space-y-4 lg:order-2">
        <AgentDetailsCard
          details={details.data}
          isLoading={details.isLoading}
          error={details.error}
          onRetry={() => details.refetch()}
          subjectName={context.bundle.display_name}
        />
        <InstallSetupForm context={context} />
      </div>
    </div>
  )
}
