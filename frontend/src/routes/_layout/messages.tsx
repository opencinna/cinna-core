import { createFileRoute, useNavigate } from "@tanstack/react-router"
import { BellOff } from "lucide-react"
import { useCallback, useEffect, useState } from "react"

import { MessagesList } from "@/components/Messages/MessagesList"
import { MutedPeopleSheet } from "@/components/Messages/MutedPeopleSheet"
import {
  type MessageView,
  useWaitingMessageCount,
} from "@/components/Messages/messageQueries"
import { Button } from "@/components/ui/button"
import { usePageHeader } from "@/routes/_layout"
import { APP_NAME } from "@/utils"

interface MessagesSearch {
  /** Absent = the inbox. */
  box?: "approve" | "sent" | "archived"
  /** 1-based; absent = the first page. */
  page?: number
}

export const Route = createFileRoute("/_layout/messages")({
  component: Messages,
  validateSearch: (search: Record<string, unknown>): MessagesSearch => {
    const page = Number(search.page)
    return {
      box:
        search.box === "approve" ||
        search.box === "sent" ||
        search.box === "archived"
          ? search.box
          : undefined,
      page: Number.isInteger(page) && page > 1 ? page : undefined,
    }
  },
  head: () => ({ meta: [{ title: `Messages - ${APP_NAME}` }] }),
})

function Messages() {
  const { box = "inbox", page = 1 } = Route.useSearch()
  const navigate = useNavigate({ from: Route.fullPath })
  const { setHeaderContent } = usePageHeader()
  const waiting = useWaitingMessageCount()
  const [mutedOpen, setMutedOpen] = useState(false)

  useEffect(() => {
    setHeaderContent(
      <>
        <div className="min-w-0">
          <h1 className="text-lg font-semibold truncate">Messages</h1>
          <p className="text-xs text-muted-foreground truncate">
            {waiting > 0
              ? `${waiting} waiting for you`
              : `From people on ${APP_NAME}`}
          </p>
        </div>
        <Button variant="outline" size="sm" onClick={() => setMutedOpen(true)}>
          <BellOff />
          Muted people
        </Button>
      </>,
    )
    return () => setHeaderContent(null)
  }, [setHeaderContent, waiting])

  // Replaced, so Back leaves the list instead of stepping through its boxes.
  const goTo = useCallback(
    (nextBox: MessageView, nextPage: number) => {
      void navigate({
        search: {
          box: nextBox === "inbox" ? undefined : nextBox,
          page: nextPage > 1 ? nextPage : undefined,
        },
        replace: true,
      })
    },
    [navigate],
  )

  return (
    <div className="p-6 md:p-8 overflow-y-auto">
      <div className="mx-auto max-w-7xl">
        <MessagesList box={box} page={page} onNavigate={goTo} />
      </div>
      <MutedPeopleSheet open={mutedOpen} onOpenChange={setMutedOpen} />
    </div>
  )
}
