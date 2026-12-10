import { createFileRoute, redirect } from '@tanstack/react-router'
import { newThreadId } from '@/lib/transcript'

export const Route = createFileRoute('/chat')({
  beforeLoad: () => {
    throw redirect({ to: '/c/$threadId', params: { threadId: newThreadId() } })
  },
})
