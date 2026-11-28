import { useMutation, useQueryClient } from "@tanstack/react-query"
import { useState } from "react"

import { type ApiError, CredentialsService } from "@/client"
import useCustomToast from "@/hooks/useCustomToast"
import { handleError } from "@/utils"

import {
  isValidSecretFilename,
  pickedSecretFileProblem,
  readSecretFileBase64,
  SECRET_FILENAME_RULE,
  sanitizeSecretFilename,
  secretFileWriteError,
} from "./secretFileErrors"

/** The write's input: the `File` handle, never its bytes. */
interface SecretFileWriteVars {
  file: File | null
  filename: string
}

interface UseSecretFileWriteOptions {
  credentialId: string
  /** The filename the field starts from, and returns to on reset. */
  initialFilename: string
  /** Upload / Replace: a pick pre-fills the field with its basename. */
  filenameFromPick: boolean
  successMessage: string
  onSuccess?: () => void
}

/**
 * An `ApiError` keeps the whole request (`this.request`), base64 included, and
 * the mutation cache keeps the error. Rethrow only what the error mapping and
 * `handleError` read: name, message, status and the response body.
 */
function withoutRequest(err: unknown): unknown {
  if (!(err instanceof Error) || !("request" in err)) return err
  const { status, body } = err as ApiError
  return Object.assign(new Error(err.message), {
    name: err.name,
    status,
    body,
  })
}

/**
 * State and mutation of one Secret file write — a first upload, a replace or
 * a rename (no `File`: `credential_data: {filename}`, the server keeps the
 * stored content). The base64 is produced inside `mutationFn` and dropped
 * with the request; the mutation's variables hold only the `File` handle, and
 * success invalidates the with-data query instead of writing into it.
 */
export function useSecretFileWrite({
  credentialId,
  initialFilename,
  filenameFromPick,
  successMessage,
  onSuccess,
}: UseSecretFileWriteOptions) {
  const queryClient = useQueryClient()
  const { showSuccessToast, showErrorToast } = useCustomToast()
  const [file, setFile] = useState<File | null>(null)
  const [filename, setFilenameState] = useState(initialFilename)
  const [serverFileError, setServerFileError] = useState<string | null>(null)
  const [serverFilenameError, setServerFilenameError] = useState<string | null>(
    null,
  )

  const invalidate = () => {
    queryClient.invalidateQueries({
      queryKey: ["credential-with-data", credentialId],
    })
    queryClient.invalidateQueries({ queryKey: ["credential", credentialId] })
    queryClient.invalidateQueries({ queryKey: ["credentials"] })
  }

  const reset = () => {
    setFile(null)
    setFilenameState(initialFilename)
    setServerFileError(null)
    setServerFilenameError(null)
  }

  const mutation = useMutation({
    mutationFn: async ({
      file: picked,
      filename: name,
    }: SecretFileWriteVars) => {
      const credentialData: Record<string, unknown> = { filename: name }
      if (picked) {
        credentialData.content_base64 = await readSecretFileBase64(picked)
        if (picked.type) credentialData.mime_type = picked.type
      }
      try {
        return await CredentialsService.updateCredential({
          id: credentialId,
          requestBody: { credential_data: credentialData },
        })
      } catch (err) {
        throw withoutRequest(err)
      }
    },
    onSuccess: () => {
      showSuccessToast(successMessage)
      reset()
      invalidate()
      onSuccess?.()
    },
    onError: (err) => {
      const mapped = secretFileWriteError(err)
      if (!mapped) {
        handleError.call(showErrorToast, err as ApiError)
        return
      }
      if (mapped.slot === "file") setServerFileError(mapped.message)
      else if (mapped.slot === "filename")
        setServerFilenameError(mapped.message)
      else {
        showErrorToast(mapped.message)
        invalidate()
      }
    },
  })

  const pick = (next: File | null) => {
    setFile(next)
    setServerFileError(null)
    if (next && filenameFromPick) {
      setFilenameState(sanitizeSecretFilename(next.name))
      setServerFilenameError(null)
    }
  }

  const setFilename = (next: string) => {
    setFilenameState(next)
    setServerFilenameError(null)
  }

  const fileError = (file && pickedSecretFileProblem(file)) || serverFileError
  const filenameValid = isValidSecretFilename(filename)
  const filenameError =
    serverFilenameError || (filenameValid ? null : SECRET_FILENAME_RULE)

  return {
    file,
    pick,
    filename,
    setFilename,
    fileError,
    filenameError,
    /** Whether the current file + filename may be sent (a pick is the caller's call). */
    isSendable: filenameValid && !fileError,
    submit: () => mutation.mutate({ file, filename }),
    isPending: mutation.isPending,
    reset,
  }
}
