import { ChevronLeft, ChevronRight } from "lucide-react"
import { type ReactNode, type RefObject, useRef, useState } from "react"

import { Button } from "@/components/ui/button"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"

/** Rows per page of a folded manage list in a half-width card. */
export const COMPACT_PAGE_SIZE = 5

/**
 * The page of `items` a compact list shows, and the props for its pager.
 *
 * The page index survives a refetch, is clamped when the list shrinks (a
 * delete on the last page lands on the new last page), and goes back to the
 * first page whenever `resetKey` changes — pass the search and filter there.
 */
export function useCompactPage<T>(items: readonly T[], resetKey = "") {
  const [page, setPage] = useState(0)
  const [lastKey, setLastKey] = useState(resetKey)
  if (lastKey !== resetKey) {
    // Adjusting state while rendering: a new search starts at page 1 without
    // a frame that shows the old page index against the new rows.
    setLastKey(resetKey)
    setPage(0)
  }

  const pageCount = Math.max(1, Math.ceil(items.length / COMPACT_PAGE_SIZE))
  const current = Math.min(page, pageCount - 1)
  if (page !== current) {
    // Write the clamp back, or a list that shrinks and grows again jumps
    // back to the page the view only pretended to leave.
    setPage(current)
  }
  const start = current * COMPACT_PAGE_SIZE

  return {
    pageItems: items.slice(start, start + COMPACT_PAGE_SIZE),
    pager: {
      page: current,
      total: items.length,
      onPageChange: setPage,
    },
  }
}

interface CompactPagerProps {
  /** Zero-based page index, already clamped. */
  page: number
  total: number
  onPageChange: (page: number) => void
  /** The plural noun after the count: "6–10 of 23 servers". */
  noun: string
}

function PageButton({
  label,
  disabled,
  onClick,
  buttonRef,
  children,
}: {
  label: string
  buttonRef: RefObject<HTMLButtonElement | null>
  disabled: boolean
  onClick: () => void
  children: ReactNode
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        {/* A disabled button gets no pointer events; the span keeps the
            tooltip reachable at the ends of the list. */}
        <span className="inline-flex">
          <Button
            variant="ghost"
            size="icon"
            className="h-7 w-7"
            ref={buttonRef}
            aria-label={label}
            disabled={disabled}
            onClick={onClick}
          >
            {children}
          </Button>
        </span>
      </TooltipTrigger>
      <TooltipContent side="top" className="text-xs">
        {label}
      </TooltipContent>
    </Tooltip>
  )
}

/**
 * The bound of a folded manage list inside a half-width card: one line under
 * the row group, the visible range on the left, previous/next on the right.
 *
 * Exists because the `DataTablePagination` footer is ~520 px wide and a
 * half-width card at 1024 has ~290 px. No page-size selector and no first/last
 * buttons — at five rows a page there is nothing for them to do. Renders
 * nothing while the whole list fits on one page.
 */
export function CompactPager({
  page,
  total,
  onPageChange,
  noun,
}: CompactPagerProps) {
  const prevRef = useRef<HTMLButtonElement>(null)
  const nextRef = useRef<HTMLButtonElement>(null)
  if (total <= COMPACT_PAGE_SIZE) return null

  const pageCount = Math.ceil(total / COMPACT_PAGE_SIZE)
  const first = page * COMPACT_PAGE_SIZE + 1
  const last = Math.min(total, first + COMPACT_PAGE_SIZE - 1)

  return (
    <div className="flex items-center justify-between pt-2 text-xs text-muted-foreground">
      <span>
        {first}–{last} of {total} {noun}
      </span>
      <div className="flex items-center gap-0.5">
        <PageButton
          label="Previous page"
          buttonRef={prevRef}
          disabled={page === 0}
          onClick={() => {
            onPageChange(page - 1)
            // The button disables itself on the first page; keep focus alive.
            if (page - 1 === 0) nextRef.current?.focus()
          }}
        >
          <ChevronLeft className="h-4 w-4" />
        </PageButton>
        <PageButton
          label="Next page"
          buttonRef={nextRef}
          disabled={page >= pageCount - 1}
          onClick={() => {
            onPageChange(page + 1)
            if (page + 1 >= pageCount - 1) prevRef.current?.focus()
          }}
        >
          <ChevronRight className="h-4 w-4" />
        </PageButton>
      </div>
    </div>
  )
}
