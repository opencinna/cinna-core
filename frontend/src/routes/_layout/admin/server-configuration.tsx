import { createFileRoute, redirect } from "@tanstack/react-router"
import { useEffect } from "react"
import { CompanyAiCredentialsCard } from "@/components/Admin/AccessPolicy/CompanyAiCredentialsCard"
import { NewUserDefaultsCard } from "@/components/Admin/AccessPolicy/NewUserDefaultsCard"
import { RegistrationCard } from "@/components/Admin/AccessPolicy/RegistrationCard"
import { SignInMethodsCard } from "@/components/Admin/AccessPolicy/SignInMethodsCard"
import { AddonsPolicyCard } from "@/components/Admin/AddonsPolicyCard"
import { BrandThemeCard } from "@/components/Admin/BrandTheme/BrandThemeCard"
import { CatalogEntriesCard } from "@/components/Admin/Catalog/CatalogEntriesCard"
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
        // they get in, what they become, what they receive — and last, the
        // public page, the one concern here that is not an access rule. What
        // users may install lives on the Catalog tab.
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 items-start">
          <RegistrationCard />
          <SignInMethodsCard />
          <NewUserDefaultsCard />
          <CompanyAiCredentialsCard />
          <LandingPageCard />
        </div>
      ),
    },
    {
      // Everything that decides what users can install: which addon sources
      // are allowed (the Addons policy, a rule about installing rather than
      // about access, so it sits here and not on Access), the bundles the
      // channel router may auto-install, and the four managed lists that used
      // to be their own admin pages — marketplaces, the MCP directory, the
      // catalog and the OAuth providers credentials connect to. Those routes
      // now redirect to `#catalog`. The lists are full-width manage tables,
      // each wrapped so the cards themselves stay ignorant of the grid.
      value: "catalog",
      title: "Catalog",
      content: (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 items-start">
          <AddonsPolicyCard />
          <AutoInstallAgentsCard />
          <div className="lg:col-span-2">
            <MarketplacesCard />
          </div>
          <div className="lg:col-span-2">
            <McpDirectoryCard />
          </div>
          <div className="lg:col-span-2">
            <CatalogEntriesCard />
          </div>
          <div className="lg:col-span-2">
            <OAuthAppsCard />
          </div>
        </div>
      ),
    },
    {
      value: "channels",
      title: "Channels",
      content: (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 items-start">
          <ServerChannelsCard />
          <ServerDebugToolsCard />
        </div>
      ),
    },
    {
      // A peer of Channels, not part of it: an email channel references a mail
      // server by id the way a Google Chat channel references its service
      // account, and the servers outlive any one channel.
      value: "mail-servers",
      title: "Mail Servers",
      content: (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
          <MailServersCard />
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
        <HashTabs tabs={tabs} />
      </div>
    </div>
  )
}
