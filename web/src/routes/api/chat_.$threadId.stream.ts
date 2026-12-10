import { createFileRoute } from '@tanstack/react-router'
import { WEB_THREAD } from '@/lib/transcript'
import { signedInUser } from '@/server/auth.server'
import { resumeResponse } from '@/server/chat.server'

// The chat page rejoins a run still going on its thread (useChat's resume), e.g. after the laptop was closed.
export const Route = createFileRoute('/api/chat_/$threadId/stream')({
  server: {
    handlers: {
      GET: async ({ request, params }) => {
        if (!(await signedInUser(request.headers))) return Response.json({ error: 'Sign in first.' }, { status: 401 })
        if (!WEB_THREAD.test(params.threadId)) return new Response(null, { status: 204 })
        return resumeResponse(params.threadId, request.signal)
      },
    },
  },
})
