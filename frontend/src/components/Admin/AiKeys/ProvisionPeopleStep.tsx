import { useQuery } from "@tanstack/react-query"

import { AdminLlmProvidersService, type AIProviderPublic } from "@/client"
import {
  UserAllowlistPicker,
  type UserAllowlistSelectedItem,
} from "@/components/Common/UserAllowlistPicker"
import { MANAGED_CREDENTIALS_QUERY_PREFIX } from "../LlmProviders/providerTypes"

interface ProvisionPeopleStepProps {
  provider: AIProviderPublic
  selected: UserAllowlistSelectedItem[]
  onChange: (next: UserAllowlistSelectedItem[]) => void
  /** The grant is in flight: nothing here may change under it. */
  busy: boolean
}

/**
 * Step 2: who gets a key from this Provider.
 *
 * People who already hold one are **excluded** from the picker rather than
 * shown as unselectable rows (a list of things to add excludes what is already
 * added); the count line says they exist, and step 3 echoes anyone the server
 * still reports in `already_members`.
 *
 * The members come from the record the Provider owns. While that read is in
 * flight the picker is disabled, so nobody already holding a key can be picked
 * before the exclusion list arrives; if it fails, the picker stays usable and
 * the server's `already_members` is the backstop.
 */
export function ProvisionPeopleStep({
  provider,
  selected,
  onChange,
  busy,
}: ProvisionPeopleStepProps) {
  const recordId = provider.owned_credential_id
  const { data: record, isPending } = useQuery({
    queryKey: [...MANAGED_CREDENTIALS_QUERY_PREFIX, "record", recordId],
    queryFn: () =>
      AdminLlmProvidersService.getManagedAiCredential({
        managedCredentialId: recordId!,
      }),
    enabled: Boolean(recordId),
    staleTime: 30_000,
  })
  const memberIds = (record?.members ?? []).map((member) => member.user_id)
  const membersLoading = Boolean(recordId) && isPending
  const holders = memberIds.length

  return (
    <div className="space-y-3 py-2">
      <div className="space-y-2">
        <UserAllowlistPicker
          label="People"
          selected={selected}
          excludeUserIds={memberIds}
          isAdding={membersLoading || busy}
          isRemoving={busy}
          searchPlaceholder="Search people…"
          emptyHint="Choose who gets a key."
          onAdd={(user) => {
            if (selected.some((item) => item.userId === user.id)) return
            onChange([
              ...selected,
              {
                id: user.id,
                userId: user.id,
                fallbackLabel: user.full_name
                  ? `${user.full_name} <${user.email}>`
                  : user.email,
              },
            ])
          }}
          onRemove={(item) =>
            onChange(selected.filter((entry) => entry.userId !== item.userId))
          }
        />
      </div>
      {holders > 0 && (
        <p className="text-xs text-muted-foreground break-words">
          {holders}{" "}
          {holders === 1 ? "person already has" : "people already have"} a key
          from {provider.name}; they aren't listed.
        </p>
      )}
    </div>
  )
}
