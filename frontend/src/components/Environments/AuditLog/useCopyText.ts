import { useCallback } from "react"

import useCustomToast from "@/hooks/useCustomToast"

/**
 * Copy a string with the house toasts: a named success ("Output copied") and
 * the clipboard failure, which is real — `navigator.clipboard` is undefined
 * outside a secure context and rejects on a denied permission.
 */
export function useCopyText() {
  const { showSuccessToast, showErrorToast } = useCustomToast()

  return useCallback(
    async (text: string, what: string) => {
      try {
        await navigator.clipboard.writeText(text)
        showSuccessToast(`${what} copied`)
      } catch {
        showErrorToast(`Couldn't copy the ${what.toLowerCase()}`)
      }
    },
    [showSuccessToast, showErrorToast],
  )
}
