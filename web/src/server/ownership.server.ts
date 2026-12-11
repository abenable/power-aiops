import { getRequest, setResponseStatus } from '@tanstack/react-start/server'
import { canChatOnThread } from '@/lib/transcript'
import { AgentApiError, agentJson } from './agent-api.server'
import { signedInUser } from './auth.server'

async function dmQuery() {
  return (await signedInUser(getRequest().headers))?.role === 'admin' ? '?include_dm=true' : ''
}

/** Signed-in user who may send/stop/resume on this web thread; 401/403 otherwise. New ids (no transcript yet) are open. */
export async function requireChatOwner(threadId: string) {
  const user = await signedInUser(getRequest().headers)
  if (!user) {
    setResponseStatus(401)
    throw new Error('Sign in first.')
  }
  try {
    const thread = await agentJson<{ actor?: string }>(`/threads/${encodeURIComponent(threadId)}${await dmQuery()}`)
    if (!canChatOnThread(thread.actor, user)) {
      setResponseStatus(403)
      throw new Error('Only the person who started this chat, or an admin, can continue it.')
    }
  } catch (error) {
    if (error instanceof AgentApiError && error.status === 404) {
      // Brand-new thread id: no transcript yet, so the next message claims ownership.
      return user
    }
    throw error
  }
  return user
}
