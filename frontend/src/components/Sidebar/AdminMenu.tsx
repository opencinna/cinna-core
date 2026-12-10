import { Link as RouterLink, useRouterState } from "@tanstack/react-router"
import {
  BookOpen,
  Server,
  Shield,
  SlidersHorizontal,
  Sparkles,
  User,
  Users,
} from "lucide-react"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import {
  SidebarMenuButton,
  SidebarMenuItem,
  useSidebar,
} from "@/components/ui/sidebar"

export function AdminMenu() {
  const { isMobile, setOpenMobile } = useSidebar()
  const router = useRouterState()
  const currentPath = router.location.pathname

  const handleMenuClick = () => {
    if (isMobile) {
      setOpenMobile(false)
    }
  }

  const isActive =
    currentPath.startsWith("/admin") ||
    currentPath === "/knowledge-sources" ||
    currentPath.startsWith("/knowledge-source/")

  return (
    <SidebarMenuItem>
      <DropdownMenu modal={false}>
        <DropdownMenuTrigger asChild>
          <SidebarMenuButton tooltip="Admin" isActive={isActive}>
            <Shield className="size-4 text-muted-foreground" />
            <span>Admin</span>
          </SidebarMenuButton>
        </DropdownMenuTrigger>
        <DropdownMenuContent
          side={isMobile ? "top" : "right"}
          align="end"
          className="w-(--radix-dropdown-menu-trigger-width) min-w-56"
        >
          <DropdownMenuItem asChild>
            <RouterLink to="/admin/users" onClick={handleMenuClick}>
              {/* One glyph per principal kind, product-wide: a person is
                  `User`, a group is `Users`. */}
              <User className="mr-2 h-4 w-4" />
              Users
            </RouterLink>
          </DropdownMenuItem>
          <DropdownMenuItem asChild>
            <RouterLink to="/admin/user-groups" onClick={handleMenuClick}>
              <Users className="mr-2 h-4 w-4" />
              User Groups
            </RouterLink>
          </DropdownMenuItem>
          <DropdownMenuItem asChild>
            <RouterLink to="/admin/agent-envs" onClick={handleMenuClick}>
              <Server className="mr-2 h-4 w-4" />
              Agent Environments
            </RouterLink>
          </DropdownMenuItem>
          <DropdownMenuItem asChild>
            <RouterLink to="/knowledge-sources" onClick={handleMenuClick}>
              <BookOpen className="mr-2 h-4 w-4" />
              Knowledge Sources
            </RouterLink>
          </DropdownMenuItem>
          <DropdownMenuItem asChild>
            <RouterLink to="/admin/ai-credentials" onClick={handleMenuClick}>
              <Sparkles className="mr-2 h-4 w-4" />
              AI Credentials
            </RouterLink>
          </DropdownMenuItem>
          <DropdownMenuItem asChild>
            <RouterLink
              to="/admin/server-configuration"
              onClick={handleMenuClick}
            >
              <SlidersHorizontal className="mr-2 h-4 w-4" />
              Server Configuration
            </RouterLink>
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
    </SidebarMenuItem>
  )
}
