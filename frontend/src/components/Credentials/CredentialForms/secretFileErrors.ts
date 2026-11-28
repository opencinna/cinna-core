/**
 * The rules and the copy of a `file` ("Secret file") credential write, in one
 * place: the client-side checks that run before a file is read, the
 * server's error codes mapped to the same sentences, and the `File` → base64
 * conversion.
 *
 * The server answers a per-file refusal with a bare code as `detail` (422:
 * `file_too_large`, `invalid_filename`, `invalid_file_content`,
 * `invalid_file_credential`) and the per-agent total cap with an object
 * (400: `{code: "file_credentials_total_too_large", message}`). A bare code
 * must never reach the user verbatim (`handleError` would print it), so every
 * write on these surfaces goes through `secretFileWriteError` first — the
 * `handlePolicyAwareError` precedent in `utils.ts`.
 */
import { formatBytes } from "@/utils/format"

/** Decoded bytes; mirrors the backend's per-file cap. */
export const SECRET_FILE_MAX_BYTES = 1_048_576

const FILENAME_PATTERN = /^[A-Za-z0-9._-]{1,128}$/

export const SECRET_FILENAME_HELP =
  "Letters, digits, dots, dashes and underscores; up to 128 characters. Agents find the file by this name."

export const SECRET_FILENAME_RULE =
  'Use letters, digits, dots, dashes and underscores (up to 128); not "." or "..".'

const EMPTY_FILE = "The file is empty or could not be read. Choose it again."
const TOO_LARGE = "This file is larger than 1 MB."
const STALE = "The stored file changed. Reload the page and try again."

export const TOTAL_CAP_CODE = "file_credentials_total_too_large"

export function isValidSecretFilename(name: string): boolean {
  return FILENAME_PATTERN.test(name) && name !== "." && name !== ".."
}

/** A picked file's basename made acceptable: other characters → `_`, ≤ 128. */
export function sanitizeSecretFilename(name: string): string {
  const cleaned = name.replace(/[^A-Za-z0-9._-]/g, "_").slice(0, 128)
  return cleaned === "" || cleaned === "." || cleaned === ".."
    ? "secret_file"
    : cleaned
}

/** Why a picked file cannot be uploaded, checked before it is read. */
export function pickedSecretFileProblem(file: File): string | null {
  if (file.size === 0) return EMPTY_FILE
  if (file.size > SECRET_FILE_MAX_BYTES) {
    return `This file is ${formatBytes(file.size)}; the limit is 1 MB (1,048,576 bytes).`
  }
  return null
}

/**
 * The file's bytes as plain base64 (no `data:` prefix). Call it inside a
 * `mutationFn` only, so the string lives for the length of the request and
 * never in component state, a query key or the React Query cache.
 */
export function readSecretFileBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onerror = () => reject(new Error(EMPTY_FILE))
    reader.onload = () => {
      const url = typeof reader.result === "string" ? reader.result : ""
      const comma = url.indexOf(",")
      const base64 = comma >= 0 ? url.slice(comma + 1) : ""
      if (!base64) reject(new Error(EMPTY_FILE))
      else resolve(base64)
    }
    reader.readAsDataURL(file)
  })
}

export type SecretFileWriteError =
  /** Under the picked file's summary line. */
  | { slot: "file"; message: string }
  /** On the File name field. */
  | { slot: "filename"; message: string }
  /** A toast, and the with-data query is refetched. */
  | { slot: "stale"; message: string }

function errorDetail(err: unknown): unknown {
  return (err as { body?: { detail?: unknown } } | null)?.body?.detail
}

/** The total-cap refusal's own sentence, or null for any other error. */
export function fileTotalCapMessage(err: unknown): string | null {
  const detail = errorDetail(err)
  if (detail && typeof detail === "object") {
    const { code, message } = detail as { code?: unknown; message?: unknown }
    if (code === TOTAL_CAP_CODE) {
      return typeof message === "string" && message
        ? message
        : "This agent's secret files would exceed the total size limit."
    }
  }
  return null
}

/**
 * Map a failed upload / replace / rename to the slot its copy belongs in, or
 * null when the error is not one of this feature's (then `handleError`).
 */
export function secretFileWriteError(
  err: unknown,
): SecretFileWriteError | null {
  const totalCap = fileTotalCapMessage(err)
  if (totalCap) return { slot: "file", message: totalCap }
  if (err instanceof Error && err.message === EMPTY_FILE) {
    return { slot: "file", message: EMPTY_FILE }
  }
  switch (errorDetail(err)) {
    case "file_too_large":
      return { slot: "file", message: TOO_LARGE }
    case "invalid_file_content":
      return { slot: "file", message: EMPTY_FILE }
    case "invalid_filename":
      return { slot: "filename", message: SECRET_FILENAME_RULE }
    case "invalid_file_credential":
      return { slot: "stale", message: STALE }
    default:
      return null
  }
}
