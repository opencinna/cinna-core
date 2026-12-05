/**
 * Coded API errors: routes that refuse with a stable, machine-readable reason
 * answer `detail = {code, message, ...extra}` (MCP directory, OAuth
 * applications). These read that shape; anything else — a plain-string
 * `detail`, a 422 validation list, a network error — yields `undefined`.
 *
 * Extracted from `Admin/McpDirectory/mcpDirectoryApi.ts` when the OAuth
 * application surfaces became its second consumer.
 */

/** The object `detail` of a coded error, or `undefined`. */
export function apiErrorDetail(
  error: unknown,
): Record<string, unknown> | undefined {
  const detail = (error as { body?: { detail?: unknown } } | null)?.body?.detail
  if (detail && typeof detail === "object" && !Array.isArray(detail)) {
    return detail as Record<string, unknown>
  }
  return undefined
}

/** The stable `detail.code`, or `undefined` for anything else. */
export function apiErrorCode(error: unknown): string | undefined {
  const code = apiErrorDetail(error)?.code
  return typeof code === "string" ? code : undefined
}
