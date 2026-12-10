import { createFileRoute } from '@tanstack/react-router'
import { operator, signedInUser } from '@/server/auth.server'
import { ChatRequest, chatResponse } from '@/server/chat.server'

export const Route = createFileRoute('/api/chat')({
  server: {
    handlers: {
      POST: async ({ request }) => {
        // JSON-only: a cross-site form or text/plain post can't reach the agent without a CORS preflight.
        if (!request.headers.get('content-type')?.startsWith('application/json')) {
          return new Response('Expected application/json', { status: 415 })
        }
        // Any role may chat and decide on held actions; the request middleware already let only signed-in users here.
        const user = await signedInUser(request.headers)
        if (!user) return Response.json({ error: 'Sign in first.' }, { status: 401 })
        const parsed = ChatRequest.safeParse(await request.json().catch(() => null))
        if (!parsed.success) return Response.json({ error: parsed.error.issues }, { status: 400 })
        // The run is the signed-in user's: the API's actor is set from the session, never from the browser.
        return chatResponse(parsed.data, request.signal, { actor: `user:${user.email}`, operator: operator(user) })
      },
    },
  },
})
