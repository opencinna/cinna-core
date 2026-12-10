import { createFileRoute, redirect } from "@tanstack/react-router"
import { useEffect } from "react"
import { NewUserDefaultsCard } from "@/components/Admin/AccessPolicy/NewUserDefaultsCard"
import { RegistrationCard } from "@/components/Admin/AccessPolicy/RegistrationCard"
import { SignInMethodsCard } from "@/components/Admin/AccessPolicy/SignInMethodsCard"
import { AddonsPolicyCard } from "@/components/Admin/AddonsPolicyCard"
import { BrandThemeCard } from "@/components/Admin/BrandTheme/BrandThemeCard"
import { CatalogEntriesCard } from "@/components/Admin/Catalog/CatalogEntriesCard"
import { CompanyAiCredentialsCard } from "@/components/Admin/CompanyAiCredentials/CompanyAiCredentialsCard"
import { DisclaimerCard } from "@/components/Admin/DisclaimerCard"
import { LandingPageCard } from "@/components/Admin/LandingPageCard"
import { LocalAgentKitCard } from "@/components/Admin/LocalAgentKitCard"
import { MailServersCard } from "@/components/Admin/MailServersCard"
import { MarketplacesCard } from "@/components/Admin/MarketplacesCard"
import { McpDirectoryCard } from "@/components/Admin/McpDirectory/McpDirectoryCard"
import { OAuthAppsCard } from "@/components/Admin/OAuthApps/OAuthAppsCard"
import { AutoInstallAgentsCard } from "@/components/Admin/ServerChannels/AutoInstallAgentsCard"
import { ServerChannelsCard } from "@/components/Admin/ServerChannels/ServerChannelsCard"
import { ServerDebugToolsCard } from "@/components/Admin/ServerChannels/ServerDebugToolsCard"
import { VoiceTranscriptionCard } from "@/components/Admin/VoiceTranscription/VoiceTranscriptionCard"
import { VoiceUsageCard } from "@/components/Admin/VoiceTranscription/VoiceUsageCard"
import { HashTabs, type TabConfig } from "@/components/Common/HashTabs"
import useAuth, { isLoggedIn } from "@/hooks/useAuth"
import { usePageHeader } from "@/routes/_layout"
import { APP_NAME } from "@/utils"

export const Route = createFileRoute("/_layout/admin/server-configuration")({
  component: AdminServerConfiguration,
  head: () => ({
    meta: [
      {
        title: `Server Configuration - Admin - ${APP_NAME}`,
      },
    ],
  }),
  beforeLoad: async ({ context }) => {
    if (!isLoggedIn()) {
      throw redirect({ to: "/login" })
    }
    // context.user is populated by the _layout auth guard.
    const user = (context as any)?.user
    if (user && !user.is_superuser) {
      throw redirect({ to: "/" })
    }
  },
})

const HASH_ALIASES = { "mail-servers": "channels" }

function AdminServerConfiguration() {
  const { setHeaderContent } = usePageHeader()
  const { user } = useAuth()

  useEffect(() => {
    setHeaderContent(
      <div className="min-w-0">
        <h1 className="text-lg font-semibold truncate">Server Configuration</h1>
        <p className="text-xs text-muted-foreground">
          Configure server-wide settings
        </p>
      </div>,
    )
    return () => setHeaderContent(null)
  }, [setHeaderContent])

  // Edge-case guard for a non-superuser that slipped past beforeLoad.
  if (user && !user.is_superuser) {
    return (
      <div className="p-6 text-center text-muted-foreground">
        You do not have permission to view this page.
      </div>
    )
  }

  const tabs: TabConfig[] = [
    {
      value: "interface",
      title: "Interface",
      content: (
        // Row 1 is what every user meets on the way in (the login disclaimer,
        // the sign-in look); the developer starter kit drops to row 2.
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 items-start">
          <DisclaimerCard />
          <BrandThemeCard />
          <LocalAgentKitCard />
        </div>
      ),
    },
    {
      // Deliberately not first: `HashTabs` lands on `tabs[0]` when there is no
      // hash, and Interface has been that landing tab. The card is addressed
      // directly as `/admin/server-configuration#access` from the startup
      // warning about the retired env settings.
      value: "access",
      title: "Access",
      content: (
        // Row-major, as the admin's own chain of questions: who may join, how
        // they get in, what they become — and last, the public page, the one
        // concern here that is not an access rule. What users may install
        // lives on Catalog; the AI keys they receive live on Credentials.
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 items-start">
          <RegistrationCard />
          <SignInMethodsCard />
          <NewUserDefaultsCard />
          <LandingPageCard />
        </div>
      ),
    },
    {
      // Everything that decides what users can install: which addon sources
      // are allowed (the Addons policy, a rule about installing rather than
      // about access, so it sits here and not on Access), the bundles the
      // channel router may auto-install, the marketplaces and the MCP
      // directory — four half-width cards, the two lists folded to five rows
      // a page. The catalog is the one full-width manage table: its rows
      // genuinely need columns. The old /admin/marketplaces, /mcp-directory
      // and /catalog routes redirect here; the OAuth providers moved to
      // Credentials.
      value: "catalog",
      title: "Catalog",
      content: (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 items-start">
          <AddonsPolicyCard />
          <AutoInstallAgentsCard />
          <MarketplacesCard />
          <McpDirectoryCard />
          <div className="lg:col-span-2">
            <CatalogEntriesCard />
          </div>
        </div>
      ),
    },
    {
      // Server-wide credential configuration: the OAuth providers users
      // connect `oauth2_app` credentials to, and the AI keys new accounts
      // receive by role. Further credential settings take the next free cell.
      value: "credentials",
      title: "Credentials",
      content: (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 items-start">
          <OAuthAppsCard />
          <CompanyAiCredentialsCard />
        </div>
      ),
    },
    {
      value: "channels",
      title: "Channels",
      content: (
        // Mail servers are a channel's transport configuration: an email
        // channel references one by id, and the servers outlive any one
        // channel. So they sit beside Channels; the debug tools, least used,
        // come last.
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 items-start">
          <ServerChannelsCard />
          <MailServersCard />
          <ServerDebugToolsCard />
        </div>
      ),
    },
    {
      // Server features that are off by default. Row-major per feature: its
      // configuration card on the left, its usage/report card on the right; a
      // later feature without a report takes the next free cell.
      value: "features",
      title: "Features",
      content: (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 items-start">
          <VoiceTranscriptionCard />
          <VoiceUsageCard />
        </div>
      ),
    },
  ]

  return (
    <div className="p-6 md:p-8 overflow-y-auto">
      <div className="mx-auto max-w-7xl">
        {/* Round 2 retired the Mail Servers tab; its cards live on Channels. */}
        <HashTabs tabs={tabs} aliases={HASH_ALIASES} />
      </div>
    </div>
  )
}
