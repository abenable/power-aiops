import { Link, getRouteApi } from '@tanstack/react-router'
import { ShieldIcon } from 'lucide-react'
import type * as React from 'react'
import { NavMain } from '@/components/nav-main'
import { NavRecent } from '@/components/nav-recent'
import { Separator } from '@/components/ui/separator'
import {
  Sidebar,
  SidebarContent,
  SidebarFooter,
  SidebarHeader,
  SidebarMenu,
  SidebarMenuBadge,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarRail,
} from '@/components/ui/sidebar'
import { MODE_INFO } from '@/lib/policy'

const root = getRouteApi('__root__')

export function AppSidebar(props: React.ComponentProps<typeof Sidebar>) {
  const { policy } = root.useLoaderData()
  const mode = policy && MODE_INFO[policy.mode].label
  return (
    <Sidebar collapsible="icon" {...props}>
      <SidebarHeader>
        <SidebarMenu>
          <SidebarMenuItem>
            <SidebarMenuButton size="lg" asChild tooltip="Marconi Lab · Power-Aware AIOps Agent">
              <Link to="/">
                <img src="/marconi-mark.png" alt="" className="size-8 shrink-0 object-contain" />
                <img src="/marconi-wordmark.png" alt="Marconi Lab @MAK" className="h-8 w-auto" />
                <Separator orientation="vertical" className="data-[orientation=vertical]:h-8 group-data-[collapsible=icon]:hidden" />
                <span className="text-xs leading-tight text-sidebar-foreground/70 group-data-[collapsible=icon]:hidden">
                  Power-Aware
                  <br />
                  AIOps Agent
                </span>
              </Link>
            </SidebarMenuButton>
          </SidebarMenuItem>
        </SidebarMenu>
      </SidebarHeader>
      <SidebarContent>
        <NavMain />
        <NavRecent />
      </SidebarContent>
      {mode && (
        <SidebarFooter>
          <SidebarMenu>
            <SidebarMenuItem>
              <SidebarMenuButton asChild tooltip={`Mode: ${mode}`}>
                <Link to="/actions" hash="mode" aria-label={`Mode: ${mode}`}>
                  <ShieldIcon />
                  <span>Mode</span>
                </Link>
              </SidebarMenuButton>
              <SidebarMenuBadge>{mode}</SidebarMenuBadge>
            </SidebarMenuItem>
          </SidebarMenu>
        </SidebarFooter>
      )}
      <SidebarRail />
    </Sidebar>
  )
}
