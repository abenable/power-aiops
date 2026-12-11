import { HeadContent, Outlet, Scripts, createRootRoute } from '@tanstack/react-router'
import type { ReactNode } from 'react'
import { AppSidebar } from '@/components/app-sidebar'
import { ErrorState, NotFoundState } from '@/components/states'
import { SidebarInset, SidebarProvider } from '@/components/ui/sidebar'
import { TooltipProvider } from '@/components/ui/tooltip'
import { getPolicy, getUser, listThreads, sidebarOpen } from '@/server/functions'
import appCss from '../styles/app.css?url'

export const Route = createRootRoute({
  head: () => ({
    meta: [
      { charSet: 'utf-8' },
      { name: 'viewport', content: 'width=device-width, initial-scale=1' },
      { name: 'color-scheme', content: 'dark' },
      { title: 'Power-Aware AIOps Agent · Marconi Lab' },
    ],
    links: [
      { rel: 'stylesheet', href: appCss },
      { rel: 'icon', type: 'image/png', href: '/favicon.png' },
    ],
  }),
  // Streamed: the page shell renders first and the sidebar's recent list fills in when it settles.
  // The policy is a file read, so it is awaited; null when the API is down or too old to serve it.
  // Signed out (only the sign-in page renders then), nothing else is fetched.
  loader: async () => {
    const user = await getUser()
    return {
      sidebarOpen: sidebarOpen(),
      user,
      recent: user ? listThreads({ data: { source: 'web', perPage: 20, mine: true } }).catch(() => null) : Promise.resolve(null),
      policy: user ? await getPolicy().catch(() => null) : null,
    }
  },
  // Mode in the sidebar should track kill-switch / mode changes without a long wait.
  staleTime: 30_000,
  shellComponent: RootDocument,
  component: RootLayout,
  errorComponent: ErrorState,
  notFoundComponent: NotFoundState,
})

function RootDocument({ children }: { children: ReactNode }) {
  return (
    <html lang="en" className="dark">
      <head>
        <HeadContent />
      </head>
      <body>
        {children}
        <Scripts />
      </body>
    </html>
  )
}

function RootLayout() {
  const { sidebarOpen, user } = Route.useLoaderData()
  if (!user) return <Outlet />
  return (
    <TooltipProvider>
      <SidebarProvider defaultOpen={sidebarOpen}>
        <AppSidebar />
        <SidebarInset>
          <Outlet />
        </SidebarInset>
      </SidebarProvider>
    </TooltipProvider>
  )
}
