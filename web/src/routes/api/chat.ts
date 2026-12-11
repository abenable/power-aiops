import { createFileRoute } from '@tanstack/react-router'
import { operator } from '@/server/auth.server'
import { ChatRequest, chatResponse } from '@/server/chat.server'
import { requireChatOwner } from '@/server/ownership.server'

export const Route = createFileRoute('/api/chat')({
  server: {
    handlers: {
      POST: async ({ request }) => {
        // JSON-only: a cross-site form or text/plain post can't reach the agent without a CORS preflight.
        if (!request.headers.get('content-type')?.startsWith('application/json')) {
          return new Response('Expected application/json', { status: 415 })
        }
        const parsed = ChatRequest.safeParse(await request.json().catch(() => null))
        if (!parsed.success) return Response.json({ error: parsed.error.issues }, { status: 400 })
        // Owner or admin only (new thread ids are open until the first run records an actor).
        let user
        try {
          user = await requireChatOwner(parsed.data.id)
        } catch (error) {
          const message = error instanceof Error ? error.message : 'Forbidden'
          const status = message === 'Sign in first.' ? 401 : 403
          return Response.json({ error: message }, { status })
        }
        // The run is the signed-in user's: the API's actor is set from the session, never from the browser.
        return chatResponse(parsed.data, request.signal, { actor: `user:${user.email}`, operator: operator(user) })
      },
    },
  },
})
