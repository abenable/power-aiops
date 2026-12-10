import { createFileRoute } from '@tanstack/react-router'
import { getRequestIP } from '@tanstack/react-start/server'
import { auth, ready } from '@/server/auth.server'

// Better Auth's own routes (sign-in, sign-out, session, admin). Its rate limit keys on
// X-Forwarded-For, which a client can make up, so the socket's address replaces it.
async function handle({ request }: { request: Request }) {
  await ready
  const headers = new Headers(request.headers)
  const ip = getRequestIP()
  if (ip) headers.set('x-forwarded-for', ip)
  else headers.delete('x-forwarded-for')
  const body = request.method === 'GET' || request.method === 'HEAD' ? undefined : await request.text()
  return auth.handler(new Request(request.url, { method: request.method, headers, body, signal: request.signal }))
}

export const Route = createFileRoute('/api/auth/$')({
  server: { handlers: { GET: handle, POST: handle } },
})
