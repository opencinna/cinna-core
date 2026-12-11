import { createFileRoute } from "@tanstack/react-router"

import { MessagePage } from "@/components/Messages/MessagePage"
import { APP_NAME } from "@/utils"

export const Route = createFileRoute("/_layout/message/$messageId")({
  component: MessageRoute,
  head: () => ({ meta: [{ title: `Message - ${APP_NAME}` }] }),
})

function MessageRoute() {
  const { messageId } = Route.useParams()
  // Keyed: a link in the conversation opens a page with its own scroll
  // position, reply and read mark, not this one with new data.
  return <MessagePage key={messageId} messageId={messageId} />
}
