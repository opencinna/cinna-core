import type { AdminTemplateInfoPublic } from "@/client"
import { ListRowGroup } from "@/components/Common/ListRow"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { AdminTemplateRow } from "./AdminTemplateRow"

interface AllTemplatesSheetProps {
  /** Every template, already sorted the way the card sorts them. */
  templates: AdminTemplateInfoPublic[]
  onShowOutdated: (envName: string) => void
  open: boolean
  onOpenChange: (open: boolean) => void
}

/**
 * The "Show all (N)" destination for the Templates card. A Sheet: the list
 * needs no search, sort or paging, and templates have no lifecycle here. The
 * rows are the card's rows, so the two hosts cannot drift.
 */
export function AllTemplatesSheet({
  templates,
  onShowOutdated,
  open,
  onOpenChange,
}: AllTemplatesSheetProps) {
  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent side="right" className="w-full sm:max-w-lg">
        <SheetHeader>
          <SheetTitle>Templates</SheetTitle>
          <SheetDescription>{templates.length} templates</SheetDescription>
        </SheetHeader>
        <div className="flex-1 overflow-y-auto px-4 pb-4 pr-2">
          <ListRowGroup>
            {templates.map((template) => (
              <AdminTemplateRow
                key={template.env_name}
                template={template}
                onShowOutdated={(envName) => {
                  onOpenChange(false)
                  onShowOutdated(envName)
                }}
              />
            ))}
          </ListRowGroup>
        </div>
      </SheetContent>
    </Sheet>
  )
}
