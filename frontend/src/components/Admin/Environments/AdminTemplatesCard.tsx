import { Layers } from "lucide-react"
import { useMemo, useState } from "react"

import type { AdminTemplateInfoPublic } from "@/client"
import { PreviewList } from "@/components/Common/PreviewList"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { AdminTemplateRow } from "./AdminTemplateRow"
import { AllTemplatesSheet } from "./AllTemplatesSheet"

interface AdminTemplatesCardProps {
  /**
   * Every template, from the list response. Always the unfiltered summary, so
   * the card does not move when the table below it is filtered.
   */
  templates: AdminTemplateInfoPublic[]
  /** Narrows the table to one template's outdated environments. */
  onShowOutdated: (envName: string) => void
}

/** Most outdated first: the rows a rollout still has to move lead the list. */
function byOutdatedThenName(
  a: AdminTemplateInfoPublic,
  b: AdminTemplateInfoPublic,
): number {
  const diff = (b.outdated_envs ?? 0) - (a.outdated_envs ?? 0)
  return diff !== 0 ? diff : a.env_name.localeCompare(b.env_name)
}

/**
 * Expected image and engine versions per environment template, and how many
 * environments still run older ones (P5 preview list). Loading and error are
 * the route's: the templates arrive in the environments list response.
 */
export function AdminTemplatesCard({
  templates,
  onShowOutdated,
}: AdminTemplatesCardProps) {
  const [isSheetOpen, setIsSheetOpen] = useState(false)
  const sorted = useMemo(
    () => [...templates].sort(byOutdatedThenName),
    [templates],
  )

  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="flex items-center gap-2 min-w-0">
          <Layers className="h-5 w-5 shrink-0" />
          Templates
        </CardTitle>
        <CardDescription>
          Expected versions per template, and how many environments still run
          older ones.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <PreviewList
          items={sorted}
          getKey={(template) => template.env_name}
          renderItem={(template) => (
            <AdminTemplateRow
              template={template}
              onShowOutdated={onShowOutdated}
            />
          )}
          errorFallback="Couldn't load templates"
          empty={
            <p className="text-sm text-muted-foreground">
              No templates found in the templates directory.
            </p>
          }
          onShowAll={() => setIsSheetOpen(true)}
        />
      </CardContent>
      <AllTemplatesSheet
        templates={sorted}
        onShowOutdated={onShowOutdated}
        open={isSheetOpen}
        onOpenChange={setIsSheetOpen}
      />
    </Card>
  )
}
