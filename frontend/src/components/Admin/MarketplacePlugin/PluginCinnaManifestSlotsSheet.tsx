import { ListRowGroup } from "@/components/Common/ListRow"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import type { MergedCredentialSlot } from "@/utils/pluginCredentials"
import { PluginCinnaManifestSlotRow } from "./PluginCinnaManifestSlotRow"

interface PluginCinnaManifestSlotsSheetProps {
  slots: MergedCredentialSlot[]
  pluginName: string
  open: boolean
  onOpenChange: (open: boolean) => void
}

/**
 * Every credential slot of a plugin — the Cinna manifest card's "Show all"
 * (S4). Same row as the card; skeleton by reference to
 * `SkillRevisionCredentialsSheet`. Read-only.
 */
export function PluginCinnaManifestSlotsSheet({
  slots,
  pluginName,
  open,
  onOpenChange,
}: PluginCinnaManifestSlotsSheetProps) {
  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent side="right" className="w-full sm:max-w-lg">
        <SheetHeader>
          <SheetTitle>Credentials</SheetTitle>
          <SheetDescription className="break-words">
            Credentials users connect when they add {pluginName}.
          </SheetDescription>
        </SheetHeader>
        <div className="flex-1 overflow-y-auto px-4 pb-4">
          <ListRowGroup>
            {slots.map((item) => (
              <PluginCinnaManifestSlotRow
                key={`${item.type}:${item.slot}`}
                item={item}
              />
            ))}
          </ListRowGroup>
        </div>
      </SheetContent>
    </Sheet>
  )
}
