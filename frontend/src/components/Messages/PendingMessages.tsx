import { Skeleton } from "@/components/ui/skeleton"

/** The Messages tables while they load: rows shaped like the real ones. */
export function PendingMessages() {
  return (
    <div className="divide-y">
      {Array.from({ length: 6 }).map((_, index) => (
        <div key={index} className="space-y-2 px-4 py-3">
          <Skeleton className="h-4 w-64 max-w-full" />
          <Skeleton className="h-3 w-full max-w-lg" />
        </div>
      ))}
    </div>
  )
}
