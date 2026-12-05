import { useMutation, useQueryClient } from "@tanstack/react-query"
import { useNavigate } from "@tanstack/react-router"
import { Plug, Plus, Search } from "lucide-react"
import { type ReactNode, useMemo, useState } from "react"

import {
  CredentialsService,
  type CredentialCreate,
  type CredentialType,
  type OAuthAppPublic,
} from "@/client"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import useAuth from "@/hooks/useAuth"
import useCustomToast from "@/hooks/useCustomToast"
import useWorkspace from "@/hooks/useWorkspace"
import { cn } from "@/lib/utils"
import { getErrorMessage, handleError } from "@/utils"
import { apiErrorCode } from "@/utils/apiErrorCode"
import {
  CREDENTIAL_TYPE_GROUPS,
  type CredentialTypeOption,
} from "@/components/Credentials/credentialTypes"
import type { AgentApiAccessMode } from "@/components/Credentials/AgentApiAccessModeInfo"
import { AgentApiKeyDialog } from "@/components/Credentials/AgentApiKeyDialog"
import { ConnectMcpProviderDialog } from "@/components/Credentials/ConnectMcpProviderDialog"
import {
  OAuthAppPills,
  oauthAppMatches,
} from "@/components/Credentials/OAuthAppPills"
import { useEnabledOauthApps } from "@/components/Credentials/useEnabledOauthApps"

type CredentialTypeKey = CredentialType

/** The picker group that also lists the admin-registered OAuth applications. */
const APPLICATIONS_GROUP = "applications"

/** OAuth-app refusals that mean the list is stale (the app changed since). */
const STALE_APP_CODES = new Set(["oauth_app_disabled", "oauth_app_not_found"])

const SSH_KEY_DEFAULT_DATA = {
  mode: "generate" as const,
  key_type: "ed25519" as const,
}

interface AddCredentialProps {
  /** Replaces the page header's "New Credential" button, e.g. in an empty state. */
  trigger?: ReactNode
}

const AddCredential = ({ trigger }: AddCredentialProps = {}) => {
  const [isOpen, setIsOpen] = useState(false)
  const [query, setQuery] = useState("")
  const [pendingType, setPendingType] = useState<CredentialTypeKey | null>(null)
  // All app pills share one type, so their pending ring is keyed by app id.
  const [pendingAppId, setPendingAppId] = useState<string | null>(null)
  const [agentApi, setAgentApi] = useState<{
    open: boolean
    mode: AgentApiAccessMode
  }>({ open: false, mode: "key" })
  const [connectMcpOpen, setConnectMcpOpen] = useState(false)
  const queryClient = useQueryClient()
  const navigate = useNavigate()
  const { showSuccessToast, showErrorToast } = useCustomToast()
  const { workspaceFilter } = useWorkspace()
  const { user } = useAuth()
  const oauthApps = useEnabledOauthApps({ enabled: isOpen })

  const normalizedQuery = query.trim().toLowerCase()
  const appsFailed = oauthApps.isError && oauthApps.data === undefined
  const hasAppMatch = (oauthApps.data?.data ?? []).some((app) =>
    oauthAppMatches(app, normalizedQuery),
  )

  const filteredGroups = useMemo(() => {
    const q = normalizedQuery
    if (!q) return CREDENTIAL_TYPE_GROUPS
    return CREDENTIAL_TYPE_GROUPS.map((group) => ({
      ...group,
      options: group.options.filter((opt) => {
        const haystack =
          `${opt.label} ${opt.keywords} ${group.label}`.toLowerCase()
        return haystack.includes(q)
      }),
    })).filter(
      (group) =>
        group.options.length > 0 ||
        // A failed app list is said whatever the search, never shown as
        // "no types match".
        (group.key === APPLICATIONS_GROUP && (hasAppMatch || appsFailed)),
    )
  }, [normalizedQuery, hasAppMatch, appsFailed])

  const createMutation = useMutation({
    mutationFn: (payload: CredentialCreate) =>
      CredentialsService.createCredential({ requestBody: payload }),
    onSuccess: (credential) => {
      showSuccessToast("Credential created — configure it below")
      handleClose()
      navigate({
        to: "/credential/$credentialId",
        params: { credentialId: credential.id },
        search: { new: 1 },
      })
    },
    onError: (err) => {
      setPendingType(null)
      setPendingAppId(null)
      const code = apiErrorCode(err)
      if (code && STALE_APP_CODES.has(code)) {
        // The app was disabled or deleted since the list loaded.
        showErrorToast(getErrorMessage(err, "That application is unavailable"))
        void oauthApps.refetch()
        return
      }
      handleError.bind(showErrorToast)(err as any)
    },
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ["credentials"] })
    },
  })

  const handleOptionClick = (option: CredentialTypeOption) => {
    // Most entries create an empty draft and land on its detail page. An
    // ``agent_api`` key can't: it is bound to a producer agent and a subject
    // user at mint time, so it opens its dialog instead. It still lives in the
    // "API & Access" group — from the outside it is just an API key for
    // external use, not an exceptional kind of access. A shareable connection
    // is minted on a producer too, by the same dialog in connection mode.
    if (option.action) {
      setIsOpen(false)
      setAgentApi({
        open: true,
        mode: option.action === "agent_api_connection" ? "connection" : "key",
      })
      return
    }
    handleSelect(option)
  }

  const handleSelect = (option: CredentialTypeOption) => {
    if (createMutation.isPending) return
    setPendingAppId(null)
    setPendingType(option.type)

    const payload: CredentialCreate = {
      name: option.defaultName,
      type: option.type,
      user_workspace_id: workspaceFilter || undefined,
    }
    // ssh_key requires credential_data at creation — default to a generated
    // ed25519 key. The user sees the resulting public key on the detail page
    // and can rotate / re-import later.
    if (option.type === "ssh_key") {
      payload.credential_data = { ...SSH_KEY_DEFAULT_DATA }
    }

    createMutation.mutate(payload)
  }

  const handleAppSelect = (app: OAuthAppPublic) => {
    if (createMutation.isPending) return
    setPendingAppId(app.id)
    createMutation.mutate({
      name: app.name,
      type: "oauth2_app",
      credential_data: { oauth_app_id: app.id },
      user_workspace_id: workspaceFilter || undefined,
    })
  }

  const handleClose = () => {
    setIsOpen(false)
    setQuery("")
    setPendingType(null)
    setPendingAppId(null)
  }

  const handleOpenChange = (open: boolean) => {
    if (!open) {
      handleClose()
    } else {
      setIsOpen(true)
    }
  }

  return (
    <>
      {/* Both agent_api products open one dialog: the personal KEY, and the
        shareable CONNECTION with no consumer agent — it lands in the
        producer's workspace and is shared (with bundle re-use) from its own
        page. Wiring a connection to one of the caller's own agents stays on
        that agent's Credentials tab ("Connect Agent API"). */}
      <AgentApiKeyDialog
        open={agentApi.open}
        onOpenChange={(open) => setAgentApi((d) => ({ ...d, open }))}
        initialMode={agentApi.mode}
      />
      <ConnectMcpProviderDialog
        open={connectMcpOpen}
        onOpenChange={setConnectMcpOpen}
        defaultWorkspaceId={workspaceFilter || undefined}
      />
      <Dialog open={isOpen} onOpenChange={handleOpenChange}>
        <DialogTrigger asChild>
          {trigger ?? (
            <Button className="my-4">
              <Plus className="mr-2" />
              New Credential
            </Button>
          )}
        </DialogTrigger>

        <DialogContent className="sm:max-w-2xl p-0 gap-0 overflow-hidden">
          <DialogHeader className="px-6 pt-6 pb-3">
            <DialogTitle>Add Credential</DialogTitle>
            <DialogDescription>
              Pick a credential type. We'll create it with a default name so you
              can fill in the details on the next page.
            </DialogDescription>
          </DialogHeader>

          <div className="px-6 pb-3 space-y-3">
            <button
              type="button"
              onClick={() => {
                setIsOpen(false)
                setConnectMcpOpen(true)
              }}
              className="flex w-full items-center gap-2 rounded-md border border-dashed px-3 py-2 text-sm font-medium text-muted-foreground transition-colors hover:bg-muted/50 hover:text-foreground"
            >
              <Plug className="h-4 w-4 shrink-0" />
              <span>Connect MCP Provider</span>
              <span className="ml-auto text-xs text-muted-foreground">
                a platform agent or external MCP server
              </span>
            </button>
            <div className="relative">
              <Search className="absolute left-2.5 top-2.5 h-4 w-4 text-muted-foreground" />
              <Input
                autoFocus
                placeholder="Search credential types…"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                className="pl-9"
              />
            </div>
          </div>

          <div className="max-h-[60vh] overflow-y-auto px-6 pb-6">
            {filteredGroups.length === 0 ? (
              <p className="text-sm text-muted-foreground py-6 text-center">
                No credential types match "{query}"
              </p>
            ) : (
              <div className="space-y-4">
                {filteredGroups.map((group) => (
                  <div key={group.key}>
                    <div className="text-xs font-semibold uppercase tracking-wide text-muted-foreground mb-2">
                      {group.label}
                    </div>
                    <div className="flex flex-wrap gap-2">
                      {group.options.map((option) => {
                        const isPending =
                          createMutation.isPending &&
                          pendingAppId === null &&
                          pendingType === option.type
                        const Icon = option.icon
                        return (
                          <button
                            key={`${option.type}:${option.action ?? ""}`}
                            type="button"
                            disabled={createMutation.isPending}
                            onClick={() => handleOptionClick(option)}
                            className={cn(
                              "inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-sm font-medium transition-colors",
                              group.badgeClass,
                              "disabled:opacity-50 disabled:cursor-not-allowed",
                              isPending &&
                                "ring-2 ring-offset-1 ring-current/40",
                            )}
                          >
                            <Icon className="h-3.5 w-3.5 shrink-0" />
                            <span>{option.label}</span>
                            {isPending && (
                              <span className="ml-1 inline-block h-3 w-3 animate-spin rounded-full border-2 border-current border-t-transparent" />
                            )}
                          </button>
                        )
                      })}
                      {group.key === APPLICATIONS_GROUP && (
                        <OAuthAppPills
                          apps={oauthApps}
                          query={normalizedQuery}
                          badgeClass={group.badgeClass}
                          pendingAppId={
                            createMutation.isPending ? pendingAppId : null
                          }
                          disabled={createMutation.isPending}
                          isSuperuser={!!user?.is_superuser}
                          onPick={handleAppSelect}
                          onLeave={handleClose}
                        />
                      )}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </DialogContent>
      </Dialog>
    </>
  )
}

export default AddCredential
