import { mkdirSync } from 'node:fs'
import { dirname } from 'node:path'
import { DatabaseSync } from 'node:sqlite'
import { betterAuth } from 'better-auth'
import { APIError } from 'better-auth/api'
import { admin } from 'better-auth/plugins'
import { ac, can, roles } from '../lib/roles.ts'

// Relative to the working directory: /app/data in the container, a mounted volume.
const file = process.env.AUTH_DB ?? 'data/auth.db'
if (file !== ':memory:') mkdirSync(dirname(file), { recursive: true })

// BETTER_AUTH_SECRET, BETTER_AUTH_URL and BETTER_AUTH_TRUSTED_ORIGINS come from the environment;
// Better Auth reads them itself and refuses to start in production without the secret.
export const auth = betterAuth({
  database: new DatabaseSync(file),
  // No sign-up: an admin adds people on the Users page, or with scripts/users.ts.
  emailAndPassword: { enabled: true, disableSignUp: true },
  plugins: [admin({ ac, roles, defaultRole: 'operator', adminRoles: ['admin'] })],
  databaseHooks: {
    user: {
      update: {
        // Runs after the admin plugin's own role check. Better Auth already refuses to remove
        // yourself; this keeps the last admin from being demoted, so someone can manage users.
        before: async (data, ctx) => {
          if (data.role === undefined || String(data.role).split(',').includes('admin') || !ctx) return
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

export class AuthError extends Error {
  status: 401 | 403
  constructor(status: 401 | 403, message: string) {
    super(message)
    this.status = status
  }
}

// The signed-in user, if their role allows `permissions`; AuthError 401 or 403 otherwise.
export async function requireUser(headers: Headers, permissions?: Parameters<typeof can>[1]) {
  const user = await signedInUser(headers)
  if (!user) throw new AuthError(401, 'Sign in first.')
  if (permissions && !can(user.role, permissions)) throw new AuthError(403, 'Only an admin can do that.')
  return user
}

// Who the API's audit log records for an approval or a change of mode.
export const operator = (user: { email: string; role?: string | null }) => `${user.email} (${user.role ?? 'operator'})`
