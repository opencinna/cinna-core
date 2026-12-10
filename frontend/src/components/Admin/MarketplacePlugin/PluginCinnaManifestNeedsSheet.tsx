import type { ReactNode } from "react"

import { ListRowGroup } from "@/components/Common/ListRow"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"

interface PluginCinnaManifestNeedsSheetProps {
  title: string
  description: string
  open: boolean
  onOpenChange: (open: boolean) => void
  /** The rows, the same ones the card shows. */
  children: ReactNode
}

/**
 * Every need of one kind (credentials, repositories or MCP servers): the
 * "Show all" of a Cinna manifest card section. Skeleton by reference to
 * `SkillRevisionCredentialsSheet`. Read-only.
 */
export function PluginCinnaManifestNeedsSheet({
  title,
  description,
  open,
  onOpenChange,
  children,
}: PluginCinnaManifestNeedsSheetProps) {
  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent side="right" className="w-full sm:max-w-lg">
        <SheetHeader>
          <SheetTitle>{title}</SheetTitle>
          <SheetDescription className="break-words">
            {description}
          </SheetDescription>
        </SheetHeader>
        <div className="flex-1 overflow-y-auto px-4 pb-4">
          <ListRowGroup>{children}</ListRowGroup>
        </div>
      </SheetContent>
    </Sheet>
  )
}
