import { useMutation, useQueryClient } from "@tanstack/react-query"

import { type UserMessageMutePublic, UserMessagesService } from "@/client"
import { ListRow, ListRowGroup, RowInfo } from "@/components/Common/ListRow"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import { formatRelativeTimestamp } from "@/components/Common/RelativeTime"
import { LoadingButton } from "@/components/ui/loading-button"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { Skeleton } from "@/components/ui/skeleton"
import useCustomToast from "@/hooks/useCustomToast"
import { invalidateUserMessages, useMutedPeople } from "./messageQueries"

function MutedPersonRow({ mute }: { mute: UserMessageMutePublic }) {
  const queryClient = useQueryClient()
  const { showSuccessToast, showErrorToast } = useCustomToast()
  const { user } = mute
  const unmute = useMutation({
    mutationFn: () => UserMessagesService.unmuteUser({ userId: user.id }),
    onSuccess: () => showSuccessToast(`${user.name} unmuted`),
    onError: () => showErrorToast(`Couldn't unmute ${user.name}. Try again.`),
    onSettled: () => invalidateUserMessages(queryClient),
  })
  const since = formatRelativeTimestamp(mute.created_at)

  return (
    <ListRow
      title={<span title={user.name}>{user.name}</span>}
      meta={<span title={user.email}>{user.email}</span>}
      flags={<RowInfo facts={[since && `Muted ${since}`]} />}
    >
      <LoadingButton
        variant="ghost"
        size="sm"
        loading={unmute.isPending}
        onClick={() => unmute.mutate()}
        aria-label={`Unmute ${user.name}`}
      >
        {unmute.isPending ? "Unmuting…" : "Unmute"}
      </LoadingButton>
    </ListRow>
  )
}

interface MutedPeopleSheetProps {
  open: boolean
  onOpenChange: (open: boolean) => void
}

export function MutedPeopleSheet({
  open,
  onOpenChange,
}: MutedPeopleSheetProps) {
  const mutes = useMutedPeople(open)

  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent side="right" className="w-full sm:max-w-sm">
        <SheetHeader>
          <SheetTitle>Muted people</SheetTitle>
          <SheetDescription>
            Their new messages go to Archived without notifying you. They aren't
            told.
          </SheetDescription>
        </SheetHeader>
        <div className="min-h-0 flex-1 overflow-y-auto px-4 pb-4">
          {mutes.data === undefined ? (
            mutes.isError ? (
              <QueryErrorAlert
                error={mutes.error}
                fallback="Couldn't load muted people."
                onRetry={() => mutes.refetch()}
              />
            ) : (
              <div className="space-y-2">
                {Array.from({ length: 3 }).map((_, index) => (
                  <Skeleton key={index} className="h-12 w-full rounded-md" />
                ))}
              </div>
            )
          ) : mutes.data.data.length === 0 ? (
            <p className="text-sm text-muted-foreground">
              You can mute a person from the menu on a message they sent you.
            </p>
          ) : (
            <ListRowGroup>
              {mutes.data.data.map((mute) => (
                <MutedPersonRow key={mute.user.id} mute={mute} />
              ))}
            </ListRowGroup>
          )}
        </div>
      </SheetContent>
    </Sheet>
  )
}
