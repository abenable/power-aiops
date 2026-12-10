import { definePlugin } from 'nitro'

// Better Auth refuses a missing secret too, but only on the first request; this stops the server starting.
export default definePlugin(() => {
  if (process.env.NODE_ENV === 'production' && !process.env.BETTER_AUTH_SECRET) {
    throw new Error('BETTER_AUTH_SECRET is not set. Make one with `openssl rand -base64 32` and put it in .env.')
  }
})
