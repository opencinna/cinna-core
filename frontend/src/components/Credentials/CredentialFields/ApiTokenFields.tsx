import { useEffect, useState } from "react"
import type { UseFormReturn } from "react-hook-form"

import { ApiError } from "@/client"
import { ServiceUriField } from "@/components/Credentials/CredentialFields/ServiceUriField"
import {
  FormControl,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form"
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"

import { ApiTokenAdvancedFields } from "./ApiTokenAdvancedFields"
import { ApiTokenDeclaredFields } from "./ApiTokenDeclaredFields"
import { type ApiTokenFormValues, shouldOpenAdvanced } from "./apiTokenParams"
import { useApiTokenParams } from "./useApiTokenParams"

interface ApiTokenFieldsProps {
  form: UseFormReturn<ApiTokenFormValues>
  /** The last save error; a 422 opens Advanced parameters (C7/C9). */
  saveError?: Error | null
}

/**
 * The api_token credential form (C7): Name and Notes on the left; Service URI,
 * API Token and the slot's declared fields on the right; auth scheme and
 * free-form params behind "Advanced parameters".
 */
export function ApiTokenFields({ form, saveError }: ApiTokenFieldsProps) {
  const { params, declared, boundIndexes, setParams } = useApiTokenParams(form)

  // Computed once from the stored data on mount; the user's toggle wins after.
  const [advancedOpen, setAdvancedOpen] = useState(() =>
    shouldOpenAdvanced(form.getValues("credential_data")),
  )

  useEffect(() => {
    // Every validation message but a too-long declared value is about
    // Advanced's content, so a 422 on save opens it.
    if (saveError instanceof ApiError && saveError.status === 422) {
      setAdvancedOpen(true)
    }
  }, [saveError])

  return (
    <div className="space-y-4">
      <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
        {/* Left Column: Name and Notes */}
        <div className="space-y-4">
          <FormField
            control={form.control}
            name="name"
            render={({ field }) => (
              <FormItem>
                <FormLabel>
                  Name <span className="text-destructive">*</span>
                </FormLabel>
                <FormControl>
                  <Input placeholder="My API Token" type="text" {...field} />
                </FormControl>
                <FormMessage />
              </FormItem>
            )}
          />
          <FormField
            control={form.control}
            name="notes"
            render={({ field }) => (
              <FormItem>
                <FormLabel>Notes</FormLabel>
                <FormControl>
                  <Textarea
                    placeholder="Additional notes..."
                    className="min-h-[200px]"
                    {...field}
                  />
                </FormControl>
                <FormMessage />
              </FormItem>
            )}
          />
        </div>

        {/* Right Column: Service URI, token, declared fields */}
        <div className="space-y-4">
          <ServiceUriField control={form.control} />
          <FormField
            control={form.control}
            name="credential_data.api_token"
            render={({ field }) => (
              <FormItem>
                <FormLabel>
                  API Token <span className="text-destructive">*</span>
                </FormLabel>
                <FormControl>
                  <Input
                    type="password"
                    placeholder="••••••••"
                    name={field.name}
                    ref={field.ref}
                    onBlur={field.onBlur}
                    onChange={field.onChange}
                    value={typeof field.value === "string" ? field.value : ""}
                  />
                </FormControl>
                <FormMessage />
              </FormItem>
            )}
          />
          <ApiTokenDeclaredFields
            declared={declared}
            params={params}
            boundIndexes={boundIndexes}
            onParamsChange={setParams}
          />
        </div>
      </div>

      <ApiTokenAdvancedFields
        form={form}
        open={advancedOpen}
        onOpenChange={setAdvancedOpen}
        params={params}
        boundIndexes={boundIndexes}
        onParamsChange={setParams}
      />
    </div>
  )
}
