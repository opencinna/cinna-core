import { useMutation, useQueryClient } from "@tanstack/react-query"

import {
  CredentialsService,
  type OAuthAppRef,
  type OAuthMetadataApp,
} from "@/client"
import { useEnabledOauthApps } from "@/components/Credentials/useEnabledOauthApps"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import useAuth from "@/hooks/useAuth"
import useCustomToast from "@/hooks/useCustomToast"
import { getErrorMessage } from "@/utils"

/**
 * The Application fact of an `oauth2_app` credential that has no grant yet
 * (S4): a `Select` of the enabled apps that saves on change. After the first
 * grant the server ignores a new app (D-1b), so the caller shows the name
 * instead. Its own mutation — the Basic Information save never sends
 * `credential_data`.
 */
export function OAuthAppSelect({
  credentialId,
  current,
  labelId,
  candidates,
  onChanged,
  triggerClassName = "h-8 w-full min-w-0",
}: {
  credentialId: string
  current: OAuthMetadataApp | null | undefined
  /** The fact label's id, so the trigger is announced as "Application". */
  labelId: string
  /**
   * The apps to offer instead of every enabled one — e.g. only those that
   * serve the credential's slot (`OauthAppsService.matchOauthApps`).
   */
  candidates?: ReadonlyArray<OAuthAppRef>
  /** After a successful save, for callers that cache other reads. */
  onChanged?: () => void
  triggerClassName?: string
}) {
  const queryClient = useQueryClient()
  const { user } = useAuth()
  const { showSuccessToast, showErrorToast } = useCustomToast()
  const apps = useEnabledOauthApps({ enabled: !candidates })
  const options = candidates ?? apps.data?.data ?? []
  // A disabled current app is not in the enabled list; keep it visible.
  const currentMissing =
    current && !options.some((app) => app.id === current.id)

  const mutation = useMutation({
    mutationFn: (appId: string) =>
      CredentialsService.updateCredential({
        id: credentialId,
        requestBody: { credential_data: { oauth_app_id: appId } },
      }),
    onSuccess: (_, appId) => {
      const name = options.find((app) => app.id === appId)?.name
      showSuccessToast(
        name ? `Application changed to ${name}` : "Application changed",
      )
      onChanged?.()
    },
    onError: (error) => {
      showErrorToast(getErrorMessage(error, "Couldn't change the application"))
      void apps.refetch()
    },
    onSettled: () => {
      void queryClient.invalidateQueries({
        queryKey: ["oauthMetadata", credentialId],
      })
      void queryClient.invalidateQueries({ queryKey: ["credentials"] })
      void queryClient.invalidateQueries({
        queryKey: ["credential", credentialId],
      })
      void queryClient.invalidateQueries({
        queryKey: ["credential-with-data", credentialId],
      })
    },
  })

  return (
    <Select
      value={current?.id ?? ""}
      onValueChange={(value) => {
        if (value && value !== current?.id) mutation.mutate(value)
      }}
      disabled={mutation.isPending || (!candidates && apps.isLoading)}
    >
      <SelectTrigger aria-labelledby={labelId} className={triggerClassName}>
        {mutation.isPending ? (
          <span className="text-muted-foreground">Saving…</span>
        ) : (
          <SelectValue placeholder="Choose an application" />
        )}
      </SelectTrigger>
      <SelectContent>
        {currentMissing && current && (
          <SelectItem value={current.id} disabled>
            {candidates ? current.name : `${current.name} (disabled)`}
          </SelectItem>
        )}
        {options.map((app) => (
          <SelectItem key={app.id} value={app.id}>
            {app.name}
          </SelectItem>
        ))}
        {!candidates && apps.isError && (
          <p className="px-2 py-1.5 text-xs text-muted-foreground">
            Couldn't load OAuth applications.
          </p>
        )}
        {!candidates &&
          apps.data &&
          options.length === 0 &&
          !currentMissing && (
            <p className="px-2 py-1.5 text-xs text-muted-foreground">
              {user?.is_superuser
                ? "No OAuth applications yet — add one in Admin › OAuth Applications."
                : "No OAuth applications yet — ask an administrator to add one."}
            </p>
          )}
      </SelectContent>
    </Select>
  )
}
