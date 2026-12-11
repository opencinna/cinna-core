import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"

import {
  type AgentPluginNeedsPublic,
  AgentsService,
  PluginNeedsService,
} from "@/client"
import useAuth from "@/hooks/useAuth"
import useCustomToast from "@/hooks/useCustomToast"
import { invalidatePluginNeeds } from "@/hooks/useGitHubStatus"
import { apiErrorCode, apiErrorDetail } from "@/utils/apiErrorCode"
import {
  MCP_SIGN_IN_UNAVAILABLE,
  pluginNeedsQueryKey,
} from "@/utils/pluginNeeds"
import { isSignInUrl } from "@/utils/signInChannel"

/**
 * What an agent's plugins still need. Only the owner is told everything and
 * can act on it; a superuser gets the rows without the details, and nobody
 * else is asked for.
 *
 * Coming back to the window reads it again, which is what clears a row after
 * the user did something on github.com.
 */
export function useAgentPluginNeeds(agentId: string) {
  const { user } = useAuth()
  const { data: agent } = useQuery({
    queryKey: ["agent", agentId],
    queryFn: () => AgentsService.readAgent({ id: agentId }),
    enabled: !!agentId,
  })
  const userId = user?.id
  const isOwner = !!agent && !!userId && agent.owner_id === userId

  const query = useQuery({
    queryKey: pluginNeedsQueryKey(agentId),
    queryFn: () => PluginNeedsService.getPluginNeeds({ agentId }),
    enabled: !!agent && (isOwner || !!user?.is_superuser),
    staleTime: 0,
  })

  return { needs: query.data, query, isOwner, userId }
}

/** What the user saw: the url, and the access of the row they saw it on. */
export interface RepositoryChoice {
  url: string | null
  access: "read" | "write" | null
}

/** `changed` and `busy` are told by the hook, in a toast. */
export function isRepositoryConflict(error: unknown): boolean {
  const code = apiErrorCode(error)
  return code === "changed" || code === "busy"
}

/** Choose or confirm the repository of one role; `url: null` clears it. */
export function useSetPluginRepository(
  agentId: string,
  linkId: string,
  role: string,
) {
  const queryClient = useQueryClient()
  const { showErrorToast } = useCustomToast()
  const queryKey = pluginNeedsQueryKey(agentId)

  return useMutation({
    mutationFn: ({ url, access }: RepositoryChoice) =>
      PluginNeedsService.setPluginRepository({
        agentId,
        linkId,
        role,
        requestBody: { url, access },
      }),
    onSuccess: async (item) => {
      // A read that started before this one must not overwrite it.
      await queryClient.cancelQueries({ queryKey })
      queryClient.setQueryData<AgentPluginNeedsPublic>(
        queryKey,
        (old) =>
          old && {
            ...old,
            plugins: old.plugins.map((plugin) =>
              plugin.link_id === item.link_id ? item : plugin,
            ),
          },
      )
    },
    onError: (error) => {
      // 409 `changed`: what was on screen is no longer so; the refetch below
      // shows what is. 409 `busy`: somebody is using the agent.
      if (!isRepositoryConflict(error)) return
      const message = apiErrorDetail(error)?.message
      showErrorToast(
        typeof message === "string" && message
          ? message
          : "The repository changed. Check it and try again.",
      )
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey })
    },
  })
}

/** Let the agent use its owner's sign-ins again. */
export function useAllowPluginSignIns(agentId: string) {
  const queryClient = useQueryClient()
  const queryKey = pluginNeedsQueryKey(agentId)

  return useMutation({
    mutationFn: () => PluginNeedsService.allowPluginSignInsAgain({ agentId }),
    onSuccess: async (needs) => {
      await queryClient.cancelQueries({ queryKey })
      queryClient.setQueryData<AgentPluginNeedsPublic>(queryKey, needs)
    },
    onError: () => {
      void queryClient.invalidateQueries({ queryKey })
    },
  })
}

/**
 * The server's name as the generated client can put it into a path. The name
 * is the plugin's, and the client escapes neither `?`, `#` nor `..`: one named
 * `../../..#` would turn "sign out" into a DELETE of the agent.
 */
function pathName(server: string): string {
  if (/[?#]|(^|\/)\.\.?(\/|$)/.test(server)) {
    throw new Error(MCP_SIGN_IN_UNAVAILABLE)
  }
  return server
}

/** Begin a sign-in to a plugin's MCP server; it opens nothing yet. */
export function useStartMcpSignIn(
  agentId: string,
  linkId: string,
  server: string,
) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: async () => {
      const start = await PluginNeedsService.startPluginMcpSignIn({
        agentId,
        linkId,
        server: pathName(server),
      })
      if (!isSignInUrl(start.authorize_url)) {
        throw new Error(MCP_SIGN_IN_UNAVAILABLE)
      }
      return start
    },
    onError: () => {
      void queryClient.invalidateQueries({
        queryKey: pluginNeedsQueryKey(agentId),
      })
    },
  })
}

/** Sign out of a plugin's MCP server, for every agent of the user. */
export function useMcpSignOut(agentId: string, linkId: string, server: string) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: async () => {
      await PluginNeedsService.endPluginMcpSignIn({
        agentId,
        linkId,
        server: pathName(server),
      })
    },
    // Not awaited: the toast is for errors only, the row catches up on its own.
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ["credentials"] })
      void invalidatePluginNeeds(queryClient)
    },
  })
}
