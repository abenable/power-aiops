import { mkdirSync, writeFileSync } from 'node:fs'
import { dirname } from 'node:path'
import { DatabaseSync } from 'node:sqlite'
import { betterAuth } from 'better-auth'
import { APIError } from 'better-auth/api'
import { admin } from 'better-auth/plugins'
import { ROLES, ac, roles } from '../lib/roles.ts'

// Relative to the working directory: /app/data in the container, a mounted volume.
const file = process.env.AUTH_DB ?? 'data/auth.db'
if (file !== ':memory:') {
  mkdirSync(dirname(file), { recursive: true })
  // Created readable by its owner only; SQLite gives its journal files the same mode.
  writeFileSync(file, '', { flag: 'a', mode: 0o600 })
}

// Exactly one known role. The admin plugin also accepts lists ("admin,operator" or an array),
// which would slip past the last-admin check below and which `can` does not grant.
function checkRole(role: unknown) {
  if (role !== undefined && !(ROLES as ReadonlyArray<unknown>).includes(role)) {
    throw new APIError('BAD_REQUEST', { message: `The role must be one of: ${ROLES.join(', ')}.` })
  }
}

// BETTER_AUTH_SECRET, BETTER_AUTH_URL and BETTER_AUTH_TRUSTED_ORIGINS come from the environment;
// Better Auth reads them itself and refuses to start in production without the secret.
export const auth = betterAuth({
  // Waits up to 5 s for a lock, for the CLI writing while the server runs.
  database: new DatabaseSync(file, { timeout: 5000 }),
  // No sign-up: an admin adds people on the Users page, or with scripts/users.ts.
  // Letter + digit is enforced in the Users form / CLI; Better Auth enforces length here.
  emailAndPassword: { enabled: true, disableSignUp: true, minPasswordLength: 10, maxPasswordLength: 128 },
  plugins: [admin({ ac, roles, defaultRole: 'operator', adminRoles: ['admin'] })],
  databaseHooks: {
    user: {
      create: { before: async (user) => checkRole(user.role) },
      update: {
        // Runs after the admin plugin's own role check. Better Auth already refuses to remove
        // yourself; this keeps the last admin from being demoted, so someone can manage users.
        before: async (data, ctx) => {
          checkRole(data.role)
          if (data.role === undefined || data.role === 'admin' || !ctx) return
          const target = (await ctx.context.internalAdapter.findUserById(ctx.body?.userId)) as { role?: string } | null
          const admins = await ctx.context.internalAdapter.countTotalUsers([{ field: 'role', value: 'admin' }])
          if (target?.role === 'admin' && admins < 2) {
            throw new APIError('BAD_REQUEST', { message: 'This is the only admin. Make someone else an admin first.' })
          }
        },
      },
    },
  },
  // On in development too. Sign-in allows 3 tries per 10 seconds per client address.
  rateLimit: { enabled: true },
  // The testbed serves plain HTTP, where a browser never sends a Secure cookie back.
  advanced: { useSecureCookies: process.env.BETTER_AUTH_URL?.startsWith('https://') ?? false },
})

// Creates the tables on first use; a no-op once they exist.
export const ready = auth.$context.then((ctx) => ctx.runMigrations())

export async function signedInUser(headers: Headers) {
  await ready
  return (await auth.api.getSession({ headers }))?.user ?? null
}

// Every page, server function and API route needs a signed-in user, except the sign-in page and
// Better Auth's own routes. Pages redirect to sign-in. Everything else gets 401; for a server
// function the body is a redirect that Start's client follows, so a page whose session has ended
// goes to sign-in rather than an error. Returns nothing when the request may go on.
export async function gate(request: Request) {
  const { pathname, search } = new URL(request.url)
  if (pathname === '/login' || pathname.startsWith('/api/auth/') || (await signedInUser(request.headers))) return
  if (request.headers.get('x-tsr-serverfn') === 'true') {
    return Response.json({ isSerializedRedirect: true, to: '/login', reloadDocument: true }, { status: 401 })
  }
  if (request.method === 'GET' && !pathname.startsWith('/api/')) {
    const back = pathname + search
    return new Response(null, { status: 302, headers: { Location: back === '/' ? '/login' : `/login?redirect=${encodeURIComponent(back)}` } })
  }
  return Response.json({ error: 'Sign in first.' }, { status: 401 })
}

// Who the API's audit log records for an approval or a change of mode.
export const operator = (user: { email: string; role?: string | null }) => `${user.email} (${user.role ?? 'operator'})`
