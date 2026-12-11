import { definePlugin } from 'nitro'

function isLoopback(host: string) {
  return host === '127.0.0.1' || host === '::1' || host === 'localhost' || host === '0.0.0.0'
}

// Better Auth refuses a missing secret too, but only on the first request; this stops the server starting.
export default definePlugin(() => {
  if (process.env.NODE_ENV === 'production' && (process.env.BETTER_AUTH_SECRET ?? '').length < 32) {
    throw new Error('BETTER_AUTH_SECRET is missing or shorter than 32 characters. Make one with `openssl rand -base64 32` and put it in .env.')
  }
  // Plain HTTP beyond loopback lets anyone on the LAN read passwords and session cookies. Prefer Tailscale or HTTPS.
  const host = process.env.HOST ?? '127.0.0.1'
  const authUrl = process.env.BETTER_AUTH_URL ?? ''
  if (!isLoopback(host) && !authUrl.startsWith('https://')) {
    console.warn(
      `[power-aiops web] HOST=${host} serves plain HTTP. Passwords and session cookies cross the network unencrypted. ` +
        'Prefer Tailscale, or set BETTER_AUTH_URL to an https:// address with TLS in front.',
    )
  }
})
