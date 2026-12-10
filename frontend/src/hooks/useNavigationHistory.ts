import { useNavigate, useRouterState } from "@tanstack/react-router"
import { useCallback, useEffect, useRef } from "react"

const STORAGE_KEY = "nav_history"
const MAX_STACK_SIZE = 50

/**
 * Tab-scoped navigation history that powers intuitive Back button behavior.
 *
 * Uses sessionStorage (unique per browser tab) to maintain a stack of visited URLs.
 * When `goBack` is called, the most recent entry is popped and navigated to.
 * Falls back to a provided default route when the stack is empty.
 *
 * Two parts:
 * - `useNavigationTracker()` — call once in the root layout to record every route change
 * - `useNavigationHistory()` — call in any page that needs a Back button
 */

function getStack(): string[] {
  try {
    const raw = sessionStorage.getItem(STORAGE_KEY)
    return raw ? JSON.parse(raw) : []
  } catch {
    return []
  }
}

function setStack(stack: string[]) {
  sessionStorage.setItem(STORAGE_KEY, JSON.stringify(stack))
}

// Module-level flag shared across hook instances in the same tab.
// Set to true before a goBack navigation so the tracker skips pushing.
let skipNextPush = false

/**
 * Records every page change into sessionStorage. Must be called once
 * in a component that is always mounted (e.g. the root layout).
 *
 * An entry is pushed only when the **pathname** changes, so switching tabs or
 * filters on one page never stacks entries. What is pushed is the left page's
 * last full href (pathname + search + hash), so Back returns to the tab,
 * filter and hash the user left — e.g. `/admin/server-configuration#catalog`.
 */
export function useNavigationTracker() {
  const currentPath = useRouterState({
    select: (state) => state.location.pathname,
  })
  const currentHref = useRouterState({
    select: (state) => state.location.href,
  })
  const prevPathRef = useRef<string | null>(null)
  const prevHrefRef = useRef<string | null>(null)

  useEffect(() => {
    if (skipNextPush) {
      skipNextPush = false
      prevPathRef.current = currentPath
      return
    }

    if (
      prevPathRef.current &&
      prevHrefRef.current &&
      prevPathRef.current !== currentPath
    ) {
      const stack = getStack()
      stack.push(prevHrefRef.current)
      if (stack.length > MAX_STACK_SIZE) {
        stack.splice(0, stack.length - MAX_STACK_SIZE)
      }
      setStack(stack)
    }

    prevPathRef.current = currentPath
  }, [currentPath])

  // Runs after the effect above (declaration order), so on a pathname change
  // the push still sees the left page's href before it is overwritten.
  useEffect(() => {
    prevHrefRef.current = currentHref
  }, [currentHref])
}

/**
 * Returns a `goBack` function that pops the most recent page from the
 * navigation stack. If the stack is empty, navigates to `fallback`.
 *
 * Both are hrefs: an entry or a fallback may carry a search and a hash
 * (`/admin/server-configuration#catalog`), and Back lands on exactly that tab
 * and filter. Entries recorded before the tracker kept hashes are plain paths,
 * which are valid hrefs too.
 */
export function useNavigationHistory() {
  const navigate = useNavigate()

  const goBack = useCallback(
    (fallback: string) => {
      const stack = getStack()
      const target = stack.pop()
      setStack(stack)

      skipNextPush = true
      navigate({ href: target || fallback })
    },
    [navigate],
  )

  return { goBack }
}
