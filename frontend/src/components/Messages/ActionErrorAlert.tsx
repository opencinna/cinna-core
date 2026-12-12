import { AlertCircle } from "lucide-react"

import { Alert, AlertDescription } from "@/components/ui/alert"

/** A refused action, above the controls that can try it again. */
export function ActionErrorAlert({ text }: { text: string }) {
  return (
    <Alert variant="destructive" className="px-3 py-2" aria-live="polite">
      <AlertCircle />
      <AlertDescription className="text-xs break-words">
        {text}
      </AlertDescription>
    </Alert>
  )
}
