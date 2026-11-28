import { zodResolver } from "@hookform/resolvers/zod"
import { useMutation, useQueryClient } from "@tanstack/react-query"
import { KeyRound } from "lucide-react"
import { useEffect } from "react"
import { useForm } from "react-hook-form"
import { z } from "zod"

import { CredentialsService, type CredentialWithData } from "@/client"
import { ServiceUriField } from "@/components/Credentials/CredentialFields/ServiceUriField"
import { CredentialSharing } from "@/components/Credentials/CredentialSharing"
import { CredentialTemplateSharing } from "@/components/Credentials/CredentialTemplateSharing"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import {
  Form,
  FormControl,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form"
import { Input } from "@/components/ui/input"
import { LoadingButton } from "@/components/ui/loading-button"
import { Textarea } from "@/components/ui/textarea"
import useCustomToast from "@/hooks/useCustomToast"
import { handleError } from "@/utils"

import { SecretFileCard, storedSecretFile } from "./SecretFileCard"

/**
 * The owned page of a `file` ("Secret file") credential: one half-width grid —
 * the Secret file card and Credential information, then Sharing and Template
 * sharing once a file is stored (an empty draft is still the Create story).
 */
export function FileCredentialView({
  credential,
}: {
  credential: CredentialWithData
}) {
  const hasFile = storedSecretFile(credential) !== null
  return (
    <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 items-start">
      <SecretFileCard credential={credential} />
      <FileCredentialInfoCard credential={credential} />
      {hasFile && <CredentialSharing credential={credential} />}
      {hasFile && <CredentialTemplateSharing credential={credential} />}
    </div>
  )
}

const infoSchema = z.object({
  name: z.string().min(1, { message: "Name is required" }),
  notes: z.string().optional(),
  service_uri: z.string().optional(),
})

type InfoFormData = z.infer<typeof infoSchema>

function infoDefaults(credential: CredentialWithData): InfoFormData {
  return {
    name: credential.name,
    notes: credential.notes ?? "",
    service_uri: credential.service_uri ?? "",
  }
}

/**
 * S3 — name, slot ID and notes. Sends those three only, never
 * `credential_data`, so a save can never touch the stored file.
 */
function FileCredentialInfoCard({
  credential,
}: {
  credential: CredentialWithData
}) {
  const queryClient = useQueryClient()
  const { showSuccessToast, showErrorToast } = useCustomToast()
  const form = useForm<InfoFormData>({
    resolver: zodResolver(infoSchema),
    mode: "onBlur",
    defaultValues: infoDefaults(credential),
  })

  useEffect(() => {
    // An upload refetches with-data; re-hydrate only a pristine form so typed,
    // unsaved edits survive it.
    if (!form.formState.isDirty) form.reset(infoDefaults(credential))
  }, [credential, form])

  const mutation = useMutation({
    mutationFn: (data: InfoFormData) =>
      CredentialsService.updateCredential({
        id: credential.id,
        requestBody: {
          name: data.name,
          notes: data.notes,
          service_uri: data.service_uri,
        },
      }),
    onSuccess: (_res, variables) => {
      showSuccessToast("Credential updated")
      form.reset(variables)
    },
    onError: handleError.bind(showErrorToast),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ["credentials"] })
      queryClient.invalidateQueries({ queryKey: ["credential", credential.id] })
      queryClient.invalidateQueries({
        queryKey: ["credential-with-data", credential.id],
      })
    },
  })

  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="flex items-center gap-2 min-w-0">
          <KeyRound className="h-5 w-5 shrink-0" />
          Credential information
        </CardTitle>
        <CardDescription>
          Name, slot ID and notes for this credential.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <Form {...form}>
          <form
            onSubmit={form.handleSubmit((data) => mutation.mutate(data))}
            className="space-y-4"
          >
            <FormField
              control={form.control}
              name="name"
              render={({ field }) => (
                <FormItem>
                  <FormLabel>
                    Name <span className="text-destructive">*</span>
                  </FormLabel>
                  <FormControl>
                    <Input placeholder="My Credential" type="text" {...field} />
                  </FormControl>
                  <FormMessage />
                </FormItem>
              )}
            />

            <ServiceUriField control={form.control} />

            <FormField
              control={form.control}
              name="notes"
              render={({ field }) => (
                <FormItem>
                  <FormLabel>Notes</FormLabel>
                  <FormControl>
                    <Textarea
                      placeholder="Additional notes..."
                      className="min-h-[100px]"
                      {...field}
                    />
                  </FormControl>
                  <FormMessage />
                </FormItem>
              )}
            />

            {form.formState.isDirty && (
              <div className="flex justify-end gap-2 pt-2">
                <Button
                  type="button"
                  variant="outline"
                  onClick={() => form.reset()}
                  disabled={mutation.isPending}
                >
                  Reset
                </Button>
                <LoadingButton type="submit" loading={mutation.isPending}>
                  Save changes
                </LoadingButton>
              </div>
            )}
          </form>
        </Form>
      </CardContent>
    </Card>
  )
}
