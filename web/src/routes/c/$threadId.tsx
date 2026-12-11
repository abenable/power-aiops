import { createFileRoute, redirect } from '@tanstack/react-router'
import { z } from 'zod'
import { Chat, threadTitle } from '@/components/chat'
import { Skeleton } from '@/components/ui/skeleton'
import { beforeRunInFlight, canChatOnThread, sourceOf, toUIMessages } from '@/lib/transcript'
import { getThread, getUser, listTools } from '@/server/functions'

export const Route = createFileRoute('/c/$threadId')({
  // The chat is live client state (streaming, scroll anchoring), so only its data is server-rendered.
  ssr: 'data-only',
  // `ask` opens the chat with that message already sent (the Reports page uses it).
  validateSearch: z.object({ ask: z.string().max(2000).optional().catch(undefined) }),
  beforeLoad: ({ params }) => {
    // Discord and API threads are read-only here: continuing them would write into that channel's memory.
    if (sourceOf(params.threadId) !== 'web') {
      throw redirect({ to: '/transcripts/$threadId', params })
    }
  },
  loader: async ({ params }) => {
    // The tool list only labels each call a read or an action; null when the API does not answer.
    const [thread, tools, user] = await Promise.all([
      getThread({ data: { threadId: params.threadId } }),
      listTools().catch(() => null),
      getUser(),
    ])
    // Someone else's web chat opens as a transcript: Approve/Deny still work there; sending does not.
    if (thread && !canChatOnThread(thread.actor, user)) {
      throw redirect({ to: '/transcripts/$threadId', params })
    }
    // A run still going (the tab was closed, or another device asked): the chat rejoins it.
    const running = !!thread?.running
    return { messages: beforeRunInFlight(toUIMessages(thread?.messages ?? [], thread?.awaiting_approval), running), tools, running }
  },
  head: ({ loaderData }) => {
    const title = loaderData && threadTitle(loaderData.messages)
    return { meta: [{ title: title ? `${title.slice(0, 60)} · Power-Aware AIOps Agent` : 'New conversation · Power-Aware AIOps Agent' }] }
  },
  pendingComponent: ChatSkeleton,
  component: ChatRoute,
})

function ChatRoute() {
  const { threadId } = Route.useParams()
  const { messages, tools, running } = Route.useLoaderData()
  const { ask } = Route.useSearch()
  return <Chat key={threadId} threadId={threadId} initialMessages={messages} tools={tools} ask={ask} running={running} />
}

function ChatSkeleton() {
  return (
    <div className="mx-auto flex h-dvh w-full max-w-3xl flex-col gap-6 p-4 pt-20">
      <Skeleton className="ml-auto h-10 w-1/2 rounded-lg" />
      <Skeleton className="h-24 w-4/5 rounded-lg" />
      <Skeleton className="mt-auto h-28 w-full rounded-xl" />
    </div>
  )
}
