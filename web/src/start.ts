import { createCsrfMiddleware, createMiddleware, createStart } from '@tanstack/react-start'
import { signedInUser } from './server/auth.server'

// Every page, server function and API route needs a signed-in user, except the sign-in page and
// Better Auth's own routes. Pages redirect to sign-in; anything else gets 401. Static files are
// served before this runs. Admin-only work checks the role again where it is done.
const signedIn = createMiddleware().server(async ({ request, pathname, handlerType, next }) => {
  if (pathname === '/login' || pathname.startsWith('/api/auth/')) return next()
  if (await signedInUser(request.headers)) return next()
  if (handlerType === 'router' && request.method === 'GET' && !pathname.startsWith('/api/')) {
    const back = pathname + new URL(request.url).search
    const location = back === '/' ? '/login' : `/login?redirect=${encodeURIComponent(back)}`
    return new Response(null, { status: 302, headers: { Location: location } })
  }
  return Response.json({ error: 'Sign in first.' }, { status: 401 })
})

export const startInstance = createStart(() => ({
  // Start's default for server functions, which a custom list replaces, so it is listed again.
  requestMiddleware: [createCsrfMiddleware({ filter: (ctx) => ctx.handlerType === 'serverFn' }), signedIn],
}))
