import { Library } from "lucide-react"

import { AdminCatalogTable } from "@/components/Admin/Catalog/AdminCatalogTable"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"

/**
 * Every agent and skill in the catalog. No header action: nothing is created
 * in the catalog from the web. The table's kind/search toolbar is the first
 * block of the content.
 */
export function CatalogEntriesCard() {
  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="flex items-center gap-2 min-w-0">
          <Library className="h-5 w-5" />
          Catalog entries
        </CardTitle>
        <CardDescription>
          Every agent and skill in the catalog, who maintains it and who can get
          it.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <AdminCatalogTable />
      </CardContent>
    </Card>
  )
}
