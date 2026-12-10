import { zodResolver } from "@hookform/resolvers/zod"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { createFileRoute, useNavigate } from "@tanstack/react-router"
import {
  ArrowLeft,
  FileText,
  KeyRound,
  Lock,
  Trash2,
  Users,
} from "lucide-react"
import { useCallback, useEffect, useState } from "react"
import { useForm } from "react-hook-form"
import { z } from "zod"
import type { CredentialPublic, CredentialWithData } from "@/client"
import { CredentialsService } from "@/client"
import NotFound from "@/components/Common/NotFound"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import { AgentApiConnectionScopesCard } from "@/components/Credentials/AgentApiConnectionScopesCard"
import { AgentApiCredentialDetail } from "@/components/Credentials/AgentApiCredentialDetail"
import { OAuthCredentialFields } from "@/components/Credentials/CredentialFields"
import {
  withDeclaredParamEntries,
  withoutBlankApiTokenParams,
} from "@/components/Credentials/CredentialFields/apiTokenParams"
import { ServiceUriField } from "@/components/Credentials/CredentialFields/ServiceUriField"
import {
  ApiTokenCredentialForm,
  FileCredentialView,
  GenericCredentialForm,
  OAuthCredentialForm,
  OdooCredentialForm,
  ServiceAccountCredentialForm,
  SSHKeyEditView,
} from "@/components/Credentials/CredentialForms"
import { CredentialResharesCard } from "@/components/Credentials/CredentialResharesCard"
import { CredentialSharing } from "@/components/Credentials/CredentialSharing"
import { CredentialTemplateSharing } from "@/components/Credentials/CredentialTemplateSharing"
import DeleteCredential from "@/components/Credentials/DeleteCredential"
import { McpProviderConnectionView } from "@/components/Credentials/McpProviderConnectionView"
import PendingItems from "@/components/Pending/PendingItems"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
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
import { useActivateEntityWorkspace } from "@/hooks/useActivateEntityWorkspace"
import useCustomToast from "@/hooks/useCustomToast"
import { useNavigationHistory } from "@/hooks/useNavigationHistory"
import { usePageHeader } from "@/routes/_layout"
import { handleError } from "@/utils"
import { isBundleReusableCredentialType } from "@/utils/credentialBundleReuse"

const formSchema = z.object({
  name: z.string().min(1, { message: "Name is required" }),
  notes: z.string().optional(),
  service_uri: z.string().optional(),
  credential_data: z.object({}).passthrough().optional(),
})

type FormData = z.infer<typeof formSchema>

function getCredentialTypeLabel(type: string): string {
  switch (type) {
    case "email_imap":
      return "Email (IMAP)"
    case "email_smtp":
      return "Email (SMTP)"
    case "odoo":
      return "Odoo"
    case "gmail_oauth":
      return "Gmail OAuth"
    case "gmail_oauth_readonly":
      return "Gmail OAuth (Read-Only)"
    case "gdrive_oauth":
      return "Google Drive OAuth"
    case "gdrive_oauth_readonly":
      return "Google Drive OAuth (Read-Only)"
    case "gcalendar_oauth":
      return "Google Calendar OAuth"
    case "gcalendar_oauth_readonly":
      return "Google Calendar OAuth (Read-Only)"
    case "gmeet_oauth":
      return "Google Meet OAuth"
    case "gmeet_oauth_readonly":
      return "Google Meet OAuth (Read-Only)"
    case "gtasks_oauth":
      return "Google Tasks OAuth"
    case "google_service_account":
      return "Google Service Account"
    case "api_token":
      return "API Token"
    case "ssh_key":
      return "SSH Key"
    case "agent_api":
      return "Agent REST API"
    case "mcp_provider":
      return "MCP Provider"
    case "file":
      return "Secret file"
    case "oauth2_app":
      return "OAuth2 Application"
    default:
      return type
  }
}

type CredentialDetailSearch = {
  new?: number
}

export const Route = createFileRoute("/_layout/credential/$credentialId")({
  component: CredentialDetail,
  validateSearch: (search: Record<string, unknown>): CredentialDetailSearch => {
    const raw = search.new
    const parsed = typeof raw === "string" ? Number(raw) : raw
    return { new: parsed === 1 ? 1 : undefined }
  },
})

// Read-only view for shared credentials
function SharedCredentialView({
  credential,
}: {
  credential: CredentialPublic
}) {
  const isReusableType = isBundleReusableCredentialType(credential.type)
  const reuseAllowed =
    !!credential.allow_sharing && !!credential.allow_bundle_reuse
  return (
    <div className="space-y-6">
      <Alert>
        <Users className="h-4 w-4" />
        <AlertTitle>Shared Credential</AlertTitle>
        <AlertDescription>
          This credential was shared with you by {credential.owner_email}. You
          can use it in your agents but cannot view or edit the credential
          details.
        </AlertDescription>
      </Alert>

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 items-start">
        <Card>
          <CardHeader className="pb-3">
            <CardTitle className="flex items-center gap-2 min-w-0">
              <KeyRound className="h-5 w-5 shrink-0" />
              Credential information
            </CardTitle>
            <CardDescription>
              Basic information about this shared credential.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <p className="text-sm font-medium text-muted-foreground">Name</p>
              <p className="text-base break-words">{credential.name}</p>
            </div>

            <div>
              <p className="text-sm font-medium text-muted-foreground">Type</p>
              <p className="text-base">
                {getCredentialTypeLabel(credential.type)}
              </p>
            </div>

            {credential.notes && (
              <div>
                <p className="text-sm font-medium text-muted-foreground">
                  Notes
                </p>
                <p className="text-base break-words">{credential.notes}</p>
              </div>
            )}

            <div>
              <p className="text-sm font-medium text-muted-foreground">Owner</p>
              <p className="text-base break-words">{credential.owner_email}</p>
            </div>

            {isReusableType && (
              <div>
                <p className="text-sm font-medium text-muted-foreground">
                  Re-use in bundles
                </p>
                {reuseAllowed ? (
                  <>
                    <p className="text-base">Allowed</p>
                    <p className="text-sm text-muted-foreground">
                      Choose <em>Embedded (shared)</em> for it on your bundle's
                      Credential provisioning.
                    </p>
                  </>
                ) : (
                  <p className="text-base break-words">
                    Not allowed by {credential.owner_email || "its owner"}
                  </p>
                )}
              </div>
            )}

            <div className="flex items-center gap-2 pt-2">
              <Badge variant="outline" className="gap-1">
                <Lock className="h-3 w-3" />
                Read-only
              </Badge>
            </div>
          </CardContent>
        </Card>

        {credential.type === "agent_api" &&
          credential.agent_api_connection_scopes != null && (
            <AgentApiConnectionScopesCard
              scopes={credential.agent_api_connection_scopes}
              description={`Set by ${credential.owner_email || "its owner"}; read-only here.`}
              reach="Your agents call with these, on top of your own scopes."
              emptyText="No scopes. Your agents get only the scopes your own grant gives you."
            />
          )}

        {isReusableType && <CredentialResharesCard credential={credential} />}
      </div>
    </div>
  )
}

// Full edit view for owned credentials
function OwnedCredentialView({
  credential,
  focusNameField,
}: {
  credential: CredentialWithData
  focusNameField: boolean
}) {
  const { credentialId } = Route.useParams()
  const queryClient = useQueryClient()
  const { showSuccessToast, showErrorToast } = useCustomToast()

  const form = useForm<FormData>({
    resolver: zodResolver(formSchema),
    mode: "onBlur",
    criteriaMode: "all",
    defaultValues: {
      name: credential.name,
      notes: credential.notes ?? "",
      service_uri: credential.service_uri ?? "",
      credential_data: withDeclaredParamEntries(
        credential.credential_data,
        credential.type,
      ),
    },
  })

  useEffect(() => {
    // Re-hydrate from the server only when the user has no unsaved edits.
    // The sharing cards (notably "Share as Template") invalidate the
    // credential-with-data query, which re-runs this effect. Without the
    // dirty guard that background refetch would reset a half-filled,
    // not-yet-saved form (e.g. a freshly created Odoo credential whose URL
    // was typed but not saved), making it look like the fields were wiped.
    if (!form.formState.isDirty) {
      form.reset({
        name: credential.name,
        notes: credential.notes ?? "",
        service_uri: credential.service_uri ?? "",
        credential_data: withDeclaredParamEntries(
          credential.credential_data,
          credential.type,
        ),
      })
    } else if (!form.formState.dirtyFields.service_uri) {
      // The server can change service_uri on its own (e.g. picking another
      // OAuth app sets that app's default). Keep the user's other edits but
      // adopt the server value, or Save would PUT the stale one as custom.
      form.resetField("service_uri", {
        defaultValue: credential.service_uri ?? "",
      })
    }
  }, [credential, form])

  useEffect(() => {
    // ssh_key and file land on their own first action, not the name.
    if (
      focusNameField &&
      credential.type !== "ssh_key" &&
      credential.type !== "file"
    ) {
      form.setFocus("name", { shouldSelect: true })
    }
  }, [focusNameField, form, credential.type])

  const mutation = useMutation({
    mutationFn: (data: FormData) => {
      // OAuth blobs are server-owned (minted by the consent flow); never send
      // them back from the edit form.
      const { credential_data: _omit, ...rest } = data
      return CredentialsService.updateCredential({
        id: credentialId,
        requestBody: isOAuthCredential ? rest : data,
      })
    },
    onSuccess: (_res, variables) => {
      showSuccessToast("Credential updated successfully")
      // Mark the form pristine after a save so the credential-with-data
      // refetch (triggered below) re-hydrates instead of being skipped by
      // the dirty guard, and so the Save/Reset buttons hide.
      form.reset(variables)
    },
    onError: handleError.bind(showErrorToast),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ["credentials"] })
      queryClient.invalidateQueries({ queryKey: ["credential", credentialId] })
      queryClient.invalidateQueries({
        queryKey: ["credential-with-data", credentialId],
      })
    },
  })

  const onSubmit = (data: FormData) => {
    // An "Add parameter" row left blank is not sent (the server would 422).
    mutation.mutate(
      credential.type === "api_token" ? withoutBlankApiTokenParams(data) : data,
    )
  }

  const isOAuthCredential = [
    "gmail_oauth",
    "gmail_oauth_readonly",
    "gdrive_oauth",
    "gdrive_oauth_readonly",
    "gcalendar_oauth",
    "gcalendar_oauth_readonly",
    "gmeet_oauth",
    "gmeet_oauth_readonly",
    "gtasks_oauth",
    "oauth2_app",
  ].includes(credential.type)

  // file ("Secret file") has its own grid: the stored file's facts with
  // Replace / Rename, a name / slot / notes form that never sends
  // credential_data, and the sharing cards once a file is stored.
  if (credential.type === "file") {
    return <FileCredentialView credential={credential} />
  }

  // ssh_key has its own dedicated edit surface: public key + fingerprint are
  // read-only with copy buttons, host_aliases / name / notes are editable, and
  // the only way to change the key material is via "Rotate key" (which posts
  // mode=generate to the update endpoint).
  if (credential.type === "ssh_key") {
    return (
      <div className="space-y-6">
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 min-w-0">
              <KeyRound className="h-5 w-5" />
              Credential Details
            </CardTitle>
            <CardDescription>
              Update metadata or rotate the key. The private key is encrypted
              and cannot be viewed or exported.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <SSHKeyEditView
              credential={credential}
              focusNameField={focusNameField}
            />
          </CardContent>
        </Card>

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 items-start">
          <CredentialSharing credential={credential} />
          <CredentialTemplateSharing credential={credential} />
        </div>
      </div>
    )
  }

  // agent_api covers two products behind one type — a machine CONNECTION
  // between two agents and an external KEY a human copies out. Neither renders
  // an editable secret form (the value is minted, never typed) and neither gets
  // a Template-sharing card. AgentApiCredentialDetail resolves which one this
  // is and owns the rest, including whether a sharing card exists at all.
  if (credential.type === "agent_api") {
    return (
      <AgentApiCredentialDetail
        credential={credential}
        justCreated={focusNameField}
      />
    )
  }

  // mcp_provider credentials are connection records too: the token / OAuth
  // secrets are managed internally, so the connection view owns the
  // metadata-only name/notes editor, the per-mode toggles, and the
  // status/test/reauthorize actions. Sharing stays (role-gated inside the
  // card); no Template-sharing card — a connection has no user-fillable
  // private fields.
  if (credential.type === "mcp_provider") {
    return (
      <div className="space-y-6">
        <McpProviderConnectionView credential={credential} />

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 items-start">
          <CredentialSharing credential={credential} />
        </div>
      </div>
    )
  }

  return (
    <div className="space-y-6">
      {/* Two-column layout for OAuth credentials */}
      {isOAuthCredential ? (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 items-start">
          {/* Left Card: Basic Information */}
          <Card>
            <CardHeader className="pb-3">
              <CardTitle className="flex items-center gap-2 min-w-0">
                <FileText className="h-5 w-5 shrink-0" />
                Basic Information
              </CardTitle>
              <CardDescription>
                Update the name and notes for this credential.
              </CardDescription>
            </CardHeader>
            <CardContent>
              <Form {...form}>
                <form
                  onSubmit={form.handleSubmit(onSubmit)}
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
                          <Input
                            placeholder="My Credential"
                            type="text"
                            {...field}
                          />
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
                        Save Changes
                      </LoadingButton>
                    </div>
                  )}
                </form>
              </Form>
            </CardContent>
          </Card>

          {/* Right Card: OAuth Authorization */}
          <OAuthCredentialFields
            credentialType={credential.type}
            credentialId={credential.id}
          />
        </div>
      ) : (
        /* Single card layout for non-OAuth credentials */
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 min-w-0">
              <KeyRound className="h-5 w-5" />
              Credential Details
            </CardTitle>
            <CardDescription>
              Update your credential information below.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <Form {...form}>
              <form
                onSubmit={form.handleSubmit(onSubmit)}
                className="space-y-4"
              >
                {credential.type === "odoo" && (
                  <OdooCredentialForm form={form} />
                )}

                {credential.type === "api_token" && (
                  <ApiTokenCredentialForm
                    form={form}
                    saveError={mutation.error}
                  />
                )}

                {(credential.type === "gmail_oauth" ||
                  credential.type === "gmail_oauth_readonly" ||
                  credential.type === "gdrive_oauth" ||
                  credential.type === "gdrive_oauth_readonly" ||
                  credential.type === "gcalendar_oauth" ||
                  credential.type === "gcalendar_oauth_readonly" ||
                  credential.type === "gmeet_oauth" ||
                  credential.type === "gmeet_oauth_readonly" ||
                  credential.type === "gtasks_oauth") && (
                  <OAuthCredentialForm
                    form={form}
                    credentialType={credential.type}
                    credentialId={credential.id}
                  />
                )}

                {(credential.type === "email_imap" ||
                  credential.type === "email_smtp") && (
                  <GenericCredentialForm
                    form={form}
                    credentialType={credential.type}
                  />
                )}

                {credential.type === "google_service_account" && (
                  <ServiceAccountCredentialForm form={form} />
                )}

                {form.formState.isDirty && (
                  <div className="flex justify-end gap-2">
                    <Button
                      type="button"
                      variant="outline"
                      onClick={() => form.reset()}
                      disabled={mutation.isPending}
                    >
                      Reset
                    </Button>
                    <LoadingButton type="submit" loading={mutation.isPending}>
                      Save Changes
                    </LoadingButton>
                  </div>
                )}
              </form>
            </Form>
          </CardContent>
        </Card>
      )}

      {/* Sharing Section - Only for owned credentials */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 items-start">
        <CredentialSharing credential={credential} />
        <CredentialTemplateSharing credential={credential} />
      </div>
    </div>
  )
}

function CredentialDetail() {
  const { credentialId } = Route.useParams()
  const search = Route.useSearch()
  const navigate = useNavigate()
  const { setHeaderContent } = usePageHeader()
  const [isDeleteOpen, setIsDeleteOpen] = useState(false)

  // `?new=1` marks "this credential was just created": AddCredential sets it so
  // the detail view can focus the name field, and the agent-api key flows set it
  // so a freshly minted key reveals its value once. We latch it and then strip
  // it from the URL so a refresh doesn't re-trigger either (and doesn't leave
  // the marker in shared links).
  //
  // Latched PER CREDENTIAL, not per mount: TanStack Router reuses this
  // component across a `credentialId` change (no `remountDeps`), so any
  // credential → credential navigation — minting a second key from the picker,
  // or just clicking through the credentials list — lands here without a
  // remount. A mount-only `useState` would carry the previous credential's
  // answer into the next one, reading "just created" as false for a key that
  // was in fact just minted.
  const [justCreated, setJustCreated] = useState(() => ({
    id: credentialId,
    value: search.new === 1,
  }))
  if (justCreated.id !== credentialId) {
    setJustCreated({ id: credentialId, value: search.new === 1 })
  }
  const focusNameField = justCreated.value
  useEffect(() => {
    if (search.new === 1) {
      navigate({
        to: "/credential/$credentialId",
        params: { credentialId },
        search: {},
        replace: true,
      })
    }
  }, [search.new, credentialId, navigate])

  // First, fetch credential metadata to check if it's shared
  const {
    data: credentialMeta,
    isLoading: metaLoading,
    error: metaError,
  } = useQuery({
    queryKey: ["credential", credentialId],
    queryFn: () => CredentialsService.readCredential({ id: credentialId }),
    enabled: !!credentialId,
  })

  useActivateEntityWorkspace(
    credentialMeta
      ? {
          entityId: credentialMeta.id,
          ownerId: credentialMeta.owner_id,
          userWorkspaceId: credentialMeta.user_workspace_id,
        }
      : undefined,
  )

  // If owned, fetch with data for editing.
  //
  // `refetchOnWindowFocus: false` is deliberate: this response carries
  // decrypted secrets, so it should cross the wire when the page needs it and
  // not once per tab switch. Nothing here depends on focus-refetch — every
  // mutation that changes this data invalidates the key explicitly.
  const {
    data: credentialWithData,
    isLoading: dataLoading,
    error: dataError,
    refetch: refetchWithData,
  } = useQuery({
    queryKey: ["credential-with-data", credentialId],
    queryFn: () =>
      CredentialsService.readCredentialWithData({ id: credentialId }),
    enabled: !!credentialId && credentialMeta?.is_shared === false,
    refetchOnWindowFocus: false,
  })

  // Both handlers are memoised on purpose: they are dependencies of the
  // header effect below, which calls setHeaderContent (state living in the
  // layout). A fresh function identity per render would make that effect
  // re-run after every header update it itself caused — an unbounded
  // setState loop ("Maximum update depth exceeded").
  const handleDeleteSuccess = useCallback(() => {
    navigate({ to: "/credentials" })
  }, [navigate])

  const { goBack } = useNavigationHistory()

  const handleBack = useCallback(() => {
    goBack("/credentials")
  }, [goBack])

  // Update header when credential loads
  useEffect(() => {
    if (credentialMeta) {
      const isShared = credentialMeta.is_shared === true
      setHeaderContent(
        <>
          <div className="flex items-center gap-3 min-w-0">
            <Button
              variant="ghost"
              size="sm"
              onClick={handleBack}
              className="shrink-0"
            >
              <ArrowLeft className="h-4 w-4" />
            </Button>
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <h1 className="text-base font-semibold truncate">
                  {credentialMeta.name}
                </h1>
                {isShared && (
                  <Badge
                    variant="outline"
                    className="gap-1 bg-blue-50 text-blue-700 border-blue-200 text-xs"
                  >
                    <Users className="h-3 w-3" />
                    Shared
                  </Badge>
                )}
              </div>
              <p className="text-xs text-muted-foreground">
                {getCredentialTypeLabel(credentialMeta.type)}
                {isShared &&
                  credentialMeta.owner_email &&
                  ` - Shared by ${credentialMeta.owner_email}`}
              </p>
            </div>
          </div>
          {/* Only show delete button for owned credentials */}
          {!isShared && credentialMeta && (
            <DeleteCredential
              credential={credentialMeta}
              onSuccess={handleDeleteSuccess}
              isOpen={isDeleteOpen}
              setIsOpen={setIsDeleteOpen}
            >
              <Button variant="destructive" size="sm" className="shrink-0">
                <Trash2 className="mr-2 h-4 w-4" />
                Delete
              </Button>
            </DeleteCredential>
          )}
        </>,
      )
    }
    return () => setHeaderContent(null)
  }, [
    credentialMeta,
    setHeaderContent,
    isDeleteOpen,
    handleBack,
    handleDeleteSuccess,
  ])

  if (metaLoading) {
    return <PendingItems />
  }

  if (metaError || !credentialMeta) {
    const isMissing =
      !metaError || (metaError as { status?: number }).status === 404
    if (isMissing) {
      return (
        <NotFound
          inline
          fallbackPath="/credentials"
          title="Credential not found"
          message="This credential doesn't exist, was deleted, or belongs to another user."
        />
      )
    }
    return (
      <div className="flex flex-col items-center justify-center py-12">
        <p className="text-destructive">Error loading credential details</p>
      </div>
    )
  }

  const isShared = credentialMeta.is_shared === true

  // For shared credentials, show read-only view immediately
  if (isShared) {
    return (
      <div className="p-6 md:p-8 overflow-y-auto">
        <div className="mx-auto max-w-7xl">
          <SharedCredentialView credential={credentialMeta} />
        </div>
      </div>
    )
  }

  if (dataError) {
    return (
      <div className="p-6 md:p-8">
        <div className="mx-auto max-w-7xl">
          <QueryErrorAlert
            error={dataError}
            fallback="Could not load this credential"
            onRetry={() => void refetchWithData()}
          />
        </div>
      </div>
    )
  }

  // For owned credentials, wait for full data to load
  if (dataLoading || !credentialWithData) {
    return <PendingItems />
  }

  return (
    <div className="p-6 md:p-8 overflow-y-auto">
      <div className="mx-auto max-w-7xl">
        {/* Keyed on the credential so navigating credential → credential starts
            every sub-view from clean state — notably the key card's reveal
            toggle, which must never carry over from one key to another. The
            route does not remount on its own (see the latch above), so without
            this key one key's revealed value could render under another key's
            identity. */}
        <OwnedCredentialView
          key={credentialId}
          credential={credentialWithData}
          focusNameField={focusNameField}
        />
      </div>
    </div>
  )
}
