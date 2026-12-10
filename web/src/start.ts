import { createCsrfMiddleware, createMiddleware, createStart } from '@tanstack/react-start'
import { gate } from './server/auth.server'

// Static files are served before this runs. Admin-only work checks the role again where it is done.
const signedIn = createMiddleware().server(async ({ request, next }) => (await gate(request)) ?? next())

export const startInstance = createStart(() => ({
  // Start's default for server functions, which a custom list replaces, so it is listed again.
  requestMiddleware: [createCsrfMiddleware({ filter: (ctx) => ctx.handlerType === 'serverFn' }), signedIn],
}))
