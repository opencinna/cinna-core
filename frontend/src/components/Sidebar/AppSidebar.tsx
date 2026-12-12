import { Link as RouterLink, useRouterState } from "@tanstack/react-router"
import { Bot, Key, MessageSquare, Bell, ClipboardList, Home, Mail, Shapes, Store } from "lucide-react"
import { useQuery, useQueryClient } from "@tanstack/react-query"

import { Logo } from "@/components/Common/Logo"
import { SidebarWorkspaceSwitcher } from "@/components/Common/WorkspaceSwitcher"
import { AgenticTeamsSwitcher } from "@/components/AgenticTeams/AgenticTeamsSwitcher"
import {
  Sidebar,
  SidebarContent,
  SidebarFooter,
  SidebarHeader,
  SidebarGroup,
  SidebarGroupContent,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarSeparator,
  useSidebar,
} from "@/components/ui/sidebar"
import useAuth from "@/hooks/useAuth"
import useRole from "@/hooks/useRole"
import useWorkspace from "@/hooks/useWorkspace"
import { type Item, Main } from "./Main"
import { User } from "./User"
import { AdminMenu } from "./AdminMenu"
import { SidebarDashboardSwitcher } from "./SidebarDashboardMenu"
import { ActivitiesService } from "@/client"
import {
  invalidateUserMessages,
  type MessageCounts,
  useMessageCounts,
} from "@/components/Messages/messageQueries"
import { cn } from "@/lib/utils"
import { useMultiEventSubscription, useConnectionStatus, EventTypes } from "@/hooks/useEventBus"

const menuItems: Item[] = [
  { icon: Home, title: "Dashboard", path: "/" },
  { icon: ClipboardList, title: "Tasks", path: "/tasks" },
  { icon: Bot, title: "Agents", path: "/agents" },
  { icon: MessageSquare, title: "Sessions", path: "/sessions" },
  {
    icon: Mail,
    title: "Messages",
    path: "/messages",
    activePrefix: "/message",
  },
  {
    icon: Shapes,
    title: "Artifacts",
    path: "/artifacts",
    activePrefix: "/artifact",
  },
  { icon: Key, title: "Credentials", path: "/credentials" },
]

/**
 * Keeps the waiting count, the Messages list and an open message fresh. Called
 * from `AppSidebar` itself: on mobile the sidebar's children are mounted only
 * while it is open.
 */
function useLiveUserMessages(): MessageCounts {
  const queryClient = useQueryClient()
  const counts = useMessageCounts()

  useMultiEventSubscription(
    [
      EventTypes.USER_MESSAGE_RECEIVED,
      EventTypes.USER_MESSAGE_UPDATED,
      EventTypes.USER_MESSAGE_DRAFT_CREATED,
      EventTypes.USER_MESSAGE_DRAFT_UPDATED,
    ],
    () => {
      void invalidateUserMessages(queryClient)
    },
  )

  return counts
}

/** "3 waiting, 1 to approve", either part left out at 0. */
function countsLabel({ waiting, drafts }: MessageCounts): string {
  return [
    waiting > 0 && `${waiting} waiting`,
    drafts > 0 && `${drafts} to approve`,
  ]
    .filter(Boolean)
    .join(", ")
}

/**
 * The menu items, with Messages' number on its entry: messages waiting plus
 * drafts to approve, both of which wait on the user.
 */
function MainMenu({ counts }: { counts: MessageCounts }) {
  const count = counts.waiting + counts.drafts
  return (
    <Main
      items={menuItems.map((item) =>
        item.path === "/messages"
          ? { ...item, badge: { count, label: countsLabel(counts) } }
          : item,
      )}
    />
  )
}

function CatalogMenu() {
  const { isMobile, setOpenMobile } = useSidebar()
  const router = useRouterState()
  // `startsWith`, not equality: the Catalog destination now has two sections
  // (`/catalog` for agent bundles, `/catalog/skills` for skills) plus the
  // bundle install route beneath it, and one sidebar entry has to stay lit on
  // all of them — a second entry per section is how a nav grows a row per route.
  const isActive = router.location.pathname.startsWith("/catalog")

  const handleMenuClick = () => {
    if (isMobile) {
      setOpenMobile(false)
    }
  }

  return (
    <SidebarMenuItem>
      <SidebarMenuButton tooltip="Catalog" isActive={isActive} asChild>
        <RouterLink to="/catalog" onClick={handleMenuClick}>
          <Store className="size-4" />
          <span>Catalog</span>
        </RouterLink>
      </SidebarMenuButton>
    </SidebarMenuItem>
  )
}

function ActivitiesMenu() {
  const { isMobile, setOpenMobile } = useSidebar()
  const router = useRouterState()
  const currentPath = router.location.pathname
  const queryClient = useQueryClient()
  const connectionStatus = useConnectionStatus()

  const { data: activityStats } = useQuery({
    queryKey: ["activity-stats"],
    queryFn: () => ActivitiesService.getActivityStats(),
    refetchInterval: 10000,
  })

  useMultiEventSubscription(
    [EventTypes.ACTIVITY_CREATED, EventTypes.ACTIVITY_UPDATED, EventTypes.ACTIVITY_DELETED],
    (event) => {
      console.log("[Sidebar] Received activity event:", event.type, event)
      queryClient.invalidateQueries({ queryKey: ["activity-stats"] })
    }
  )

  const handleMenuClick = () => {
    if (isMobile) {
      setOpenMobile(false)
    }
  }

  const isActive = currentPath === "/activities"
  const hasActionRequired = (activityStats?.action_required_count || 0) > 0
  const hasUnread = (activityStats?.unread_count || 0) > 0

  const statusDotColor = {
    connected: "bg-green-500",
    connecting: "bg-yellow-500",
    disconnected: "bg-red-500",
  }[connectionStatus]

  const statusLabel = {
    connected: "Online",
    connecting: "Connecting...",
    disconnected: "Offline",
  }[connectionStatus]

  return (
    <SidebarMenuItem>
      <SidebarMenuButton tooltip={`Activities (${statusLabel})`} isActive={isActive} asChild>
        <RouterLink to="/activities" onClick={handleMenuClick}>
          <span className="relative">
            <Bell
              className={cn(
                "size-4",
                hasUnread && !hasActionRequired && "text-primary",
                hasActionRequired && "text-destructive"
              )}
            />
            <span
              className={cn(
                "absolute -top-0.5 -right-0.5 size-1.5 rounded-full border border-sidebar-background",
                statusDotColor
              )}
            />
          </span>
          <span>Activities</span>
        </RouterLink>
      </SidebarMenuButton>
    </SidebarMenuItem>
  )
}


export function AppSidebar() {
  const { user: currentUser } = useAuth()
  const { isDeveloper } = useRole()
  const { workspacesEnabled } = useWorkspace()
  const messageCounts = useLiveUserMessages()

  // Workspace switcher visibility follows the user's `workspacesEnabled`
  // preference (Settings → Interface). Dashboard / agentic-teams switchers
  // and the admin menu stay developer-tier.
  return (
    <Sidebar collapsible="icon">
      <SidebarHeader className="px-4 py-6 group-data-[collapsible=icon]:px-0 group-data-[collapsible=icon]:items-center">
        <Logo variant="responsive" />
      </SidebarHeader>
      <SidebarContent>
        {workspacesEnabled && (
          <>
            <SidebarGroup>
              <SidebarGroupContent>
                <SidebarMenu>
                  <SidebarWorkspaceSwitcher />
                </SidebarMenu>
              </SidebarGroupContent>
            </SidebarGroup>
            <SidebarSeparator />
          </>
        )}
        <MainMenu counts={messageCounts} />
      </SidebarContent>
      <SidebarFooter>
        <SidebarGroup className="p-0">
          <SidebarGroupContent>
            <SidebarMenu>
              <ActivitiesMenu />
              <CatalogMenu />
              {isDeveloper && <SidebarDashboardSwitcher />}
              {isDeveloper && <AgenticTeamsSwitcher />}
              {currentUser?.is_superuser && <AdminMenu />}
              <User user={currentUser} />
            </SidebarMenu>
          </SidebarGroupContent>
        </SidebarGroup>
      </SidebarFooter>
    </Sidebar>
  )
}

export default AppSidebar
