import { useQuery } from "@tanstack/react-query"
import { Link } from "@tanstack/react-router"

import { AdminAiProvidersService, type AIProviderPublic } from "@/client"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import { Badge } from "@/components/ui/badge"
import { Skeleton } from "@/components/ui/skeleton"
import { AI_PROVIDERS_QUERY_KEY } from "../LlmProviders/providerTypes"

/**
 * What one Provider does when it gives someone a key, in the sentence both
 * the source tile and step 2's header use.
 */
export function provisionSentence(
  provider: AIProviderPublic,
  vendor: string,
): string {
  return provider.kind === "minted"
    ? `Creates a new key for each person at ${vendor}`
    : "Gives each person a copy of this provider's shared key"
}

function GroupHeading({ children }: { children: string }) {
  return (
    <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
      {children}
    </p>
  )
}

const TILE_CLASS =
  "w-full rounded-md border p-3 text-left transition-colors hover:bg-muted/50"

interface ProvisionSourceStepProps {
  enabled: boolean
  typeLabel: (type: AIProviderPublic["type"]) => string
  onChooseProvider: (provider: AIProviderPublic) => void
  onChooseManual: () => void
  /** Leaves the dialog for the Providers tab (empty state's link). */
  onLeave: () => void
}

/**
 * Step 1: where the keys come from — one tile per connected Provider, then
 * *Manually*. Each tile acts on click (choosing is advancing), so they are
 * plain buttons, not a radio group with a Next.
 */
export function ProvisionSourceStep({
  enabled,
  typeLabel,
  onChooseProvider,
  onChooseManual,
  onLeave,
}: ProvisionSourceStepProps) {
  const { data, isPending, isError, error, refetch } = useQuery({
    queryKey: AI_PROVIDERS_QUERY_KEY,
    queryFn: () => AdminAiProvidersService.listAiProviders(),
    staleTime: 60_000,
    enabled,
  })
  const providers = data ?? []

  return (
    <div className="space-y-4 py-2">
      <section className="space-y-2">
        <GroupHeading>From a provider</GroupHeading>
        {isPending ? (
          <div className="space-y-2">
            <Skeleton className="h-[60px] w-full rounded-md" />
            <Skeleton className="h-[60px] w-full rounded-md" />
          </div>
        ) : isError ? (
          <QueryErrorAlert
            compact
            error={error}
            fallback="Couldn't load the providers."
            onRetry={() => void refetch()}
          />
        ) : providers.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            No providers are connected yet.{" "}
            <Link
              to="/admin/ai-credentials"
              hash="providers"
              className="text-primary hover:underline"
              onClick={onLeave}
            >
              Connect a provider
            </Link>
          </p>
        ) : (
          <div className="max-h-[40vh] space-y-2 overflow-y-auto pr-2">
            {providers.map((provider) => {
              const vendor = typeLabel(provider.type)
              return (
                <button
                  key={provider.id}
                  type="button"
                  className={TILE_CLASS}
                  onClick={() => onChooseProvider(provider)}
                >
                  <span className="flex min-w-0 items-center gap-2">
                    <span className="truncate text-sm font-medium">
                      {provider.name}
                    </span>
                    <Badge variant="secondary" className="h-5 shrink-0">
                      {vendor}
                    </Badge>
                  </span>
                  <span className="mt-0.5 block text-xs text-muted-foreground">
                    {provisionSentence(provider, vendor)}
                  </span>
                </button>
              )
            })}
          </div>
        )}
      </section>

      <section className="space-y-2">
        <GroupHeading>Manually</GroupHeading>
        <button type="button" className={TILE_CLASS} onClick={onChooseManual}>
          <span className="block text-sm font-medium">Manually</span>
          <span className="mt-0.5 block text-xs text-muted-foreground">
            Enter a key yourself and choose who holds it.
          </span>
        </button>
      </section>
    </div>
  )
}
