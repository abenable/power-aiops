import { createFileRoute } from '@tanstack/react-router'
import { WEB_THREAD } from '@/lib/transcript'
import { resumeResponse } from '@/server/chat.server'
import { requireChatOwner } from '@/server/ownership.server'

// The chat page rejoins a run still going on its thread (useChat's resume), e.g. after the laptop was closed.
export const Route = createFileRoute('/api/chat_/$threadId/stream')({
  server: {
    handlers: {
      GET: async ({ params, request }) => {
        if (!WEB_THREAD.test(params.threadId)) return new Response(null, { status: 204 })
        try {
          await requireChatOwner(params.threadId)
        } catch (error) {
          const message = error instanceof Error ? error.message : 'Forbidden'
          return Response.json({ error: message }, { status: message === 'Sign in first.' ? 401 : 403 })
        }
        return resumeResponse(params.threadId, request.signal)
      },
    },
  },
})
