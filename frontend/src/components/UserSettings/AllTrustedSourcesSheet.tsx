import type { CapabilitySourceTrustPublic } from "@/client"
import { ListRowGroup } from "@/components/Common/ListRow"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { TrustedSourceRow } from "./TrustedSourceRow"

/** "Show all (N)" for the Auto-install sources card; the card's rows. */
export function AllTrustedSourcesSheet({
  rows,
  open,
  onOpenChange,
}: {
  rows: CapabilitySourceTrustPublic[]
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent side="right" className="w-full sm:max-w-lg">
        <SheetHeader>
          <SheetTitle>Auto-install sources</SheetTitle>
          <SheetDescription>
            {rows.length === 1 ? "1 source" : `${rows.length} sources`}
          </SheetDescription>
        </SheetHeader>
        <div className="flex-1 overflow-y-auto pb-4 pl-4 pr-6">
          {rows.length === 0 ? (
            <p className="text-sm text-muted-foreground">
              No source installs without asking.
            </p>
          ) : (
            <ListRowGroup>
              {rows.map((row) => (
                <TrustedSourceRow key={row.id} row={row} />
              ))}
            </ListRowGroup>
          )}
        </div>
      </SheetContent>
    </Sheet>
  )
}
