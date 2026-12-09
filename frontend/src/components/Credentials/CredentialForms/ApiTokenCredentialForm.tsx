import type { UseFormReturn } from "react-hook-form"
import { ApiTokenFields } from "@/components/Credentials/CredentialFields"
import type { ApiTokenFormValues } from "@/components/Credentials/CredentialFields/apiTokenParams"

interface ApiTokenCredentialFormProps {
  form: UseFormReturn<ApiTokenFormValues>
  /** The last save error; a 422 opens Advanced parameters. */
  saveError?: Error | null
}

export function ApiTokenCredentialForm({
  form,
  saveError,
}: ApiTokenCredentialFormProps) {
  return <ApiTokenFields form={form} saveError={saveError} />
}
