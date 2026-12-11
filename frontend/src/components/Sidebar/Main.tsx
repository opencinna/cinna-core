import { Link as RouterLink, useRouterState } from "@tanstack/react-router"
import type { LucideIcon } from "lucide-react"

import {
  SidebarGroup,
  SidebarGroupContent,
  SidebarMenu,
  SidebarMenuBadge,
  SidebarMenuButton,
  SidebarMenuItem,
  useSidebar,
} from "@/components/ui/sidebar"

export type Item = {
  icon: LucideIcon
  title: string
  path: string
  /**
   * Also lit on every path under this prefix (the artifact list lights on
   * `/artifact/<id>` too). Equality on `path` stays the default.
   */
  activePrefix?: string
  /** A count beside the title; nothing is shown at 0. */
  badge?: { count: number; label: string }
}

interface MainProps {
  items: Item[]
}

export function Main({ items }: MainProps) {
  const { isMobile, setOpenMobile } = useSidebar()
  const router = useRouterState()
  const currentPath = router.location.pathname

  const handleMenuClick = () => {
    if (isMobile) {
      setOpenMobile(false)
    }
  }

  return (
    <SidebarGroup>
      <SidebarGroupContent>
        <SidebarMenu>
          {items.map((item) => {
            const isActive =
              currentPath === item.path ||
              (item.activePrefix !== undefined &&
                currentPath.startsWith(item.activePrefix))
            const badge =
              item.badge && item.badge.count > 0 ? item.badge : undefined

            return (
              <SidebarMenuItem key={item.title}>
                <SidebarMenuButton
                  tooltip={
                    badge ? `${item.title} (${badge.label})` : item.title
                  }
                  isActive={isActive}
                  asChild
                >
                  <RouterLink to={item.path} onClick={handleMenuClick}>
                    {badge ? (
                      <span className="relative">
                        <item.icon className="size-4" />
                        <span className="absolute -top-0.5 -right-0.5 hidden size-1.5 rounded-full border border-sidebar-background bg-primary group-data-[collapsible=icon]:block" />
                      </span>
                    ) : (
                      <item.icon />
                    )}
                    <span>
                      {item.title}
                      {badge && (
                        <span className="sr-only">, {badge.label}</span>
                      )}
                    </span>
                  </RouterLink>
                </SidebarMenuButton>
                {badge && (
                  <SidebarMenuBadge aria-hidden="true">
                    {badge.count > 99 ? "99+" : badge.count}
                  </SidebarMenuBadge>
                )}
              </SidebarMenuItem>
            )
          })}
        </SidebarMenu>
      </SidebarGroupContent>
    </SidebarGroup>
  )
}
