import { useInfiniteQuery, useQueryClient } from "@tanstack/react-query"
import { Check, Loader2, Lock } from "lucide-react"
import { useEffect, useState } from "react"

import {
  type GitHubRepositoryPublic,
  GithubService,
  type PluginNeedsRepository,
} from "@/client"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"
import { Skeleton } from "@/components/ui/skeleton"
import {
  isRepositoryConflict,
  useSetPluginRepository,
} from "@/hooks/useAgentPluginNeeds"
import { GITHUB_QUERY_KEY, useGitHubStatus } from "@/hooks/useGitHubStatus"
import { cn } from "@/lib/utils"
import { apiErrorDetail } from "@/utils/apiErrorCode"
import { pluginNeedsQueryKey } from "@/utils/pluginNeeds"

const COULD_NOT_READ = "Your repositories could not be read."

function messageOf(error: unknown, fallback: string): string {
  const message = apiErrorDetail(error)?.message
  return typeof message === "string" && message ? message : fallback
}

interface RepositoryPickerProps {
  agentId: string
  linkId: string
  need: PluginNeedsRepository
}

/**
 * S2: choose the repository a plugin uses for one role. A popover because its
 * hosts are dialogs; `modal`, or its list can't be scrolled inside one.
 */
export function RepositoryPicker(props: RepositoryPickerProps) {
  const { need } = props
  const [open, setOpen] = useState(false)
  const label = need.url ? "Change" : "Choose"

  return (
    <Popover modal open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          type="button"
          size="sm"
          variant={need.url ? "ghost" : "default"}
          aria-label={`${label} the ${need.role} repository`}
        >
          {label}
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="end"
        collisionPadding={16}
        aria-label={`Choose the ${need.role} repository`}
        className="w-[min(24rem,calc(100vw-2rem))] p-0"
      >
        <PickerBody {...props} onSaved={() => setOpen(false)} />
      </PopoverContent>
    </Popover>
  )
}

/** Mounted only while the popover is open, so each opening starts afresh. */
function PickerBody({
  agentId,
  linkId,
  need,
  onSaved,
}: RepositoryPickerProps & { onSaved: () => void }) {
  const queryClient = useQueryClient()
  const [search, setSearch] = useState("")
  const [query, setQuery] = useState("")
  const { data: status } = useGitHubStatus()
  const save = useSetPluginRepository(agentId, linkId, need.role)
  const savingUrl = save.isPending ? save.variables?.url : null

  useEffect(() => {
    const timer = setTimeout(() => setQuery(search.trim()), 300)
    return () => clearTimeout(timer)
  }, [search])

  const list = useInfiniteQuery({
    queryKey: [...GITHUB_QUERY_KEY, "repositories", need.owner || "", query],
    queryFn: async ({ pageParam }) => {
      try {
        return await GithubService.listGithubRepositories({
          owner: need.owner || undefined,
          q: query || undefined,
          cursor: pageParam,
        })
      } catch (error) {
        // Signed out elsewhere or expired: the dialog behind offers the
        // sign-in once it knows.
        const code = apiErrorDetail(error)?.code
        if (code === "sign_in" || code === "reconnect") {
          void queryClient.invalidateQueries({
            queryKey: pluginNeedsQueryKey(agentId),
          })
        }
        throw error
      }
    },
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (last) => last.next_cursor || undefined,
    retry: false,
  })

  const pages = list.data?.pages ?? []
  const repositories = pages.flatMap((page) => page.data)
  const installUrl = pages[0]?.install_url || status?.install_url
  const truncated = pages.some((page) => page.truncated)

  const choose = (repository: GitHubRepositoryPublic) => {
    if (save.isPending) return
    save.mutate(
      { url: repository.url, access: need.access },
      { onSuccess: onSaved },
    )
  }

  return (
    <>
      <div className="space-y-2 p-2">
        {need.description && (
          <p className="px-1 text-xs break-words text-muted-foreground">
            {need.description}
          </p>
        )}
        <Input
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          placeholder="Search repositories"
          aria-label="Search repositories"
          className="h-8"
        />
      </div>

      <div className="max-h-60 overflow-y-auto pr-2 pb-1">
        {list.isPending ? (
          <div className="space-y-1 px-3 py-1">
            {[0, 1, 2].map((row) => (
              <Skeleton key={row} className="h-7 w-full" />
            ))}
          </div>
        ) : !list.data ? (
          <div className="space-y-2 px-3 py-2" role="alert">
            <p className="text-xs break-words text-destructive">
              {messageOf(list.error, COULD_NOT_READ)}
            </p>
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-7 text-xs"
              disabled={list.isFetching}
              onClick={() => void list.refetch()}
            >
              Try again
            </Button>
          </div>
        ) : repositories.length === 0 ? (
          <p className="px-3 py-2 text-xs break-words text-muted-foreground">
            {query
              ? "No repository matches."
              : need.owner
                ? `Cinna can't reach a repository of ${need.owner} yet.`
                : "Cinna can't reach any of your repositories yet."}
          </p>
        ) : (
          <>
            <div
              role="radiogroup"
              aria-label={`Repositories for ${need.role}`}
              aria-busy={save.isPending}
            >
              {repositories.map((repository) => (
                <RepositoryOption
                  key={repository.url}
                  repository={repository}
                  chosen={
                    repository.url.toLowerCase() === need.url?.toLowerCase()
                  }
                  saving={savingUrl === repository.url}
                  disabled={save.isPending}
                  onChoose={() => choose(repository)}
                />
              ))}
            </div>
            {list.isFetchNextPageError && (
              <p className="px-3 py-1 text-xs text-destructive" role="alert">
                {messageOf(list.error, COULD_NOT_READ)}
              </p>
            )}
            {list.hasNextPage && (
              <button
                type="button"
                className="w-full px-3 py-1.5 text-left text-sm text-muted-foreground transition-colors hover:bg-accent focus-visible:bg-accent focus-visible:outline-none"
                disabled={list.isFetchingNextPage}
                onClick={() => void list.fetchNextPage()}
              >
                {list.isFetchingNextPage ? "Loading…" : "Show more"}
              </button>
            )}
          </>
        )}
      </div>

      {save.isError && !isRepositoryConflict(save.error) && (
        <p
          className="border-t px-3 py-2 text-xs break-words text-destructive"
          role="alert"
        >
          {messageOf(save.error, "Couldn't save the repository. Try again.")}
        </p>
      )}

      {(truncated || installUrl) && (
        <div className="space-y-1 border-t px-3 py-2 text-xs">
          {truncated && (
            <p className="text-muted-foreground">
              Not every repository is listed.
            </p>
          )}
          {installUrl && (
            // Coming back to this window reads the list again.
            <a
              href={installUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="block underline-offset-4 hover:underline focus-visible:underline"
            >
              Not listed? Allow more repositories
            </a>
          )}
        </div>
      )}
    </>
  )
}

function RepositoryOption({
  repository,
  chosen,
  saving,
  disabled,
  onChoose,
}: {
  repository: GitHubRepositoryPublic
  chosen: boolean
  saving: boolean
  disabled: boolean
  onChoose: () => void
}) {
  return (
    // biome-ignore lint/a11y/useSemanticElements: a click saves, so this is a button that says which one is chosen.
    <button
      type="button"
      role="radio"
      aria-checked={chosen}
      aria-disabled={disabled}
      onClick={onChoose}
      className={cn(
        "flex w-full items-center gap-2 px-3 py-1.5 text-left text-sm transition-colors hover:bg-accent focus-visible:bg-accent focus-visible:outline-none",
        chosen && "bg-accent/50",
        disabled && !saving && "opacity-50",
      )}
    >
      <Check
        className={cn("h-4 w-4 shrink-0", chosen ? "opacity-100" : "opacity-0")}
      />
      <span className="min-w-0 truncate">
        {repository.owner}/{repository.name}
      </span>
      {repository.private && (
        <>
          <Lock className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
          <span className="sr-only">Private</span>
        </>
      )}
      {saving && (
        <span className="ml-auto flex shrink-0 items-center gap-1.5 text-xs text-muted-foreground">
          <Loader2 className="h-3.5 w-3.5 animate-spin" />
          Saving…
        </span>
      )}
    </button>
  )
}
