import { createFileRoute } from "@tanstack/react-router"

import { FileLinkPage } from "@/components/Files/FileLinkPage"
import { APP_NAME } from "@/utils"

export const Route = createFileRoute("/_layout/files/$fileId")({
  component: FileRoute,
  head: () => ({ meta: [{ title: `File - ${APP_NAME}` }] }),
})

function FileRoute() {
  const { fileId } = Route.useParams()
  // Keyed: another file's link opens a fresh page, not this one with new data.
  return <FileLinkPage key={fileId} fileId={fileId} />
}
