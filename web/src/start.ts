import { createCsrfMiddleware, createMiddleware, createStart } from '@tanstack/react-start'
import { gate } from './server/auth.server'

// Static files are served before this runs. Admin-only work checks the role again where it is done.
const signedIn = createMiddleware().server(async ({ request, next }) => (await gate(request)) ?? next())

function needsCsrf(ctx: { handlerType?: string; request: Request }) {
  if (ctx.handlerType === 'serverFn') return true
  // Chat mutations too: JSON Content-Type alone is not enough if cookies were ever SameSite=None.
  if (ctx.request.method === 'GET' || ctx.request.method === 'HEAD' || ctx.request.method === 'OPTIONS') return false
  const path = new URL(ctx.request.url).pathname
  if (path.startsWith('/api/auth/')) return false
  return path.startsWith('/api/chat')
}

export const startInstance = createStart(() => ({
  // Start's default for server functions, which a custom list replaces, so it is listed again.
  requestMiddleware: [createCsrfMiddleware({ filter: needsCsrf }), signedIn],
}))
