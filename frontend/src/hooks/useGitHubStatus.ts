import {
  type QueryClient,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query"
import { useCallback, useEffect, useState } from "react"

import { type GitHubStatusPublic, GithubService } from "@/client"

/** Prefix of everything read through the user's GitHub sign-in. */
export const GITHUB_QUERY_KEY = ["github"] as const
export const GITHUB_STATUS_QUERY_KEY = ["github", "status"] as const

/**
 * Re-read what depends on the GitHub sign-in: GitHub itself, and every agent's
 * `["agent", agentId, "plugin-needs"]`.
 */
export function invalidateGitHub(queryClient: QueryClient): Promise<unknown> {
  return Promise.all([
    queryClient.invalidateQueries({ queryKey: GITHUB_QUERY_KEY }),
    invalidatePluginNeeds(queryClient),
  ])
}

/** Every agent's, for a sign-in that serves them all. */
export function invalidatePluginNeeds(queryClient: QueryClient): Promise<void> {
  return queryClient.invalidateQueries({
    predicate: ({ queryKey }) =>
      queryKey[0] === "agent" && queryKey[2] === "plugin-needs",
  })
}

/** The user's GitHub sign-in as the server last read it. */
export function useGitHubStatus() {
  return useQuery({
    queryKey: GITHUB_STATUS_QUERY_KEY,
    queryFn: () => GithubService.getGithubStatus(),
  })
}

/** Have the server read GitHub again (it does so at most every 10 s). */
export function useGitHubRefresh() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: () => GithubService.refreshGithubStatus(),
    onSuccess: async (status) => {
      // A read that started before this one must not overwrite it.
      await queryClient.cancelQueries({ queryKey: GITHUB_STATUS_QUERY_KEY })
      queryClient.setQueryData<GitHubStatusPublic>(
        GITHUB_STATUS_QUERY_KEY,
        status,
      )
      await invalidatePluginNeeds(queryClient)
    },
  })
}

/**
 * For the links that open GitHub to change what Cinna reaches: call the
 * returned function in the link's `onClick`, and each return to this window
 * from then on reads GitHub again. A failure is silent: the user did not ask.
 */
export function useRefreshGitHubOnReturn(): () => void {
  const [left, setLeft] = useState(false)
  const { mutate } = useGitHubRefresh()

  useEffect(() => {
    if (!left) return
    const onFocus = () => mutate()
    window.addEventListener("focus", onFocus)
    return () => window.removeEventListener("focus", onFocus)
  }, [left, mutate])

  return useCallback(() => setLeft(true), [])
}
