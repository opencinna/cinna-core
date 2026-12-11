import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { useEffect, useRef, useState } from "react"

import {
  ApiError,
  type GitHubDeviceFlowPublic,
  type GitHubDeviceStatePublic,
  type GitHubStatusPublic,
  GithubService,
} from "@/client"
import useCustomToast from "@/hooks/useCustomToast"
import {
  GITHUB_STATUS_QUERY_KEY,
  invalidateGitHub,
  useGitHubStatus,
} from "@/hooks/useGitHubStatus"
import { apiErrorDetail } from "@/utils/apiErrorCode"

const UNREACHABLE = "GitHub could not be reached. Try again in a moment."

/** How the last sign-in ended without a connection. */
export type GitHubSignInFailure =
  | { kind: "denied" | "expired" }
  | { kind: "failed"; message: string }

const isNotFound = (error: unknown) =>
  error instanceof ApiError && error.status === 404

/** The flow's state once it is over; `undefined` while it is still pending. */
function endOf(
  data: GitHubDeviceStatePublic | undefined,
  error: unknown,
): Exclude<GitHubDeviceStatePublic["state"], "pending"> | undefined {
  // The flow is gone: replaced, cancelled in another tab, or cleaned up.
  if (isNotFound(error)) return "expired"
  return data && data.state !== "pending" ? data.state : undefined
}

function startMessage(error: unknown): string {
  const message = apiErrorDetail(error)?.message
  return typeof message === "string" && message ? message : UNREACHABLE
}

/**
 * Signing in to GitHub with its device flow: start, poll, cancel. A flow
 * already in progress (a reload, another tab) is picked up from the status.
 *
 * The flow is kept here once seen: the status stops naming it the moment it
 * ends, before the poll has said how.
 */
export function useGitHubSignIn() {
  const queryClient = useQueryClient()
  const { showSuccessToast, showErrorToast } = useCustomToast()
  const { data: status } = useGitHubStatus()

  const [flow, setFlow] = useState<GitHubDeviceFlowPublic | null>(null)
  const [failure, setFailure] = useState<GitHubSignInFailure | null>(null)
  // The last flow that is over; a status read late may still name it.
  const [overId, setOverId] = useState<string | null>(null)

  const live = status?.device
  if (!flow && live && live.flow_id !== overId) {
    setFlow(live)
    setFailure(null)
  }

  const setCachedFlow = (device: GitHubDeviceFlowPublic | null) =>
    queryClient.setQueryData<GitHubStatusPublic>(
      GITHUB_STATUS_QUERY_KEY,
      (old) => old && { ...old, device },
    )

  const start = useMutation({
    mutationFn: () => GithubService.startGithubSignIn(),
    // The user code must not outlive the flow in the cache.
    gcTime: 0,
    onSuccess: (started) => {
      // Cached too, so the step resumes if it was closed meanwhile.
      setCachedFlow(started)
      setFailure(null)
      setFlow(started)
    },
    onError: (error) =>
      setFailure({ kind: "failed", message: startMessage(error) }),
  })

  const resetStart = start.reset

  const cancel = useMutation({
    mutationFn: async (flowId: string) => {
      try {
        await GithubService.cancelGithubSignIn({ flowId })
      } catch (error) {
        if (!isNotFound(error)) throw error
      }
    },
    onSuccess: (_, flowId) => {
      setCachedFlow(null)
      setOverId(flowId)
      setFlow(null)
      setFailure(null)
      // The sign-in may have completed first: plugin needs change too.
      return invalidateGitHub(queryClient)
    },
    onError: () => showErrorToast("Couldn't cancel the sign-in. Try again."),
  })

  const poll = useQuery({
    // Outside `["github"]`, which is invalidated when this one says connected.
    queryKey: ["github-sign-in", flow?.flow_id],
    queryFn: () =>
      GithubService.pollGithubSignIn({ flowId: flow?.flow_id ?? "" }),
    enabled: flow !== null,
    // A failed poll changes nothing; the next one is an interval away.
    retry: false,
    refetchInterval: ({ state }) =>
      endOf(state.data, state.error)
        ? false
        : Math.max(flow?.interval ?? 5, 1) * 1000,
    refetchOnWindowFocus: ({ state }) => !endOf(state.data, state.error),
  })

  const end = flow ? endOf(poll.data, poll.error) : undefined
  const handledId = useRef<string | null>(null)

  useEffect(() => {
    if (!flow || !end || handledId.current === flow.flow_id) return
    handledId.current = flow.flow_id

    const finish = () => {
      setOverId(flow.flow_id)
      setFlow(null)
      queryClient.setQueryData<GitHubStatusPublic>(
        GITHUB_STATUS_QUERY_KEY,
        (old) => old && { ...old, device: null },
      )
      resetStart()
    }
    if (end === "connected") {
      showSuccessToast("GitHub is connected")
      // The code stays up until the new status is in.
      void invalidateGitHub(queryClient).then(finish)
      return
    }
    setFailure(
      end === "failed" ? { kind: end, message: UNREACHABLE } : { kind: end },
    )
    finish()
    void queryClient.invalidateQueries({ queryKey: GITHUB_STATUS_QUERY_KEY })
  }, [flow, end, queryClient, showSuccessToast, resetStart])

  return {
    /** The sign-in waiting for the user's approval on GitHub. */
    flow,
    failure,
    start: () => start.mutate(),
    isStarting: start.isPending,
    cancel: () => {
      if (flow) cancel.mutate(flow.flow_id)
    },
    isCancelling: cancel.isPending,
  }
}
