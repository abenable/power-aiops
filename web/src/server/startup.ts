import { definePlugin } from 'nitro'

// Better Auth refuses a missing secret too, but only on the first request; this stops the server starting.
export default definePlugin(() => {
  if (process.env.NODE_ENV === 'production' && (process.env.BETTER_AUTH_SECRET ?? '').length < 32) {
    throw new Error('BETTER_AUTH_SECRET is missing or shorter than 32 characters. Make one with `openssl rand -base64 32` and put it in .env.')
  }
})
