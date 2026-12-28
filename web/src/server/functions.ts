import { createIsomorphicFn, createServerFn } from '@tanstack/react-start'
import { getCookie, getRequest, setResponseStatus } from '@tanstack/react-start/server'
import { APIError } from 'better-auth/api'
import { z } from 'zod'
import { Password } from '@/lib/password'
import type { AgentTool, Thread, TranscriptMessage } from '@/lib/transcript'
import { WEB_THREAD } from '@/lib/transcript'
import type { AgentNode } from '@/components/node-table'
import type { PowerState } from '@/components/power-card'
import { MODES } from '@/lib/policy'
import type { AgentEvent, AuditEntry, Halt, InboxEvent, Policy, Schedule } from '@/lib/policy'
import { ROLES, can, modePermission } from '@/lib/roles'
import type { Role } from '@/lib/roles'
import { AgentApiError, agentJson } from './agent-api.server'
import { auth, operator, signedInUser } from './auth.server'
import { decide } from './chat.server'
import { requireChatOwner } from './ownership.server'

// The signed-in user if their role allows `permissions`; otherwise a 401 or 403 and the reason.
async function allowed(permissions: Parameters<typeof can>[1]) {
  const user = await signedInUser(getRequest().headers)
  if (user && can(user.role, permissions)) return user
  setResponseStatus(user ? 403 : 401)
  throw new Error(user ? 'Only an admin can do that.' : 'Sign in first.')
}

// Discord DM transcripts, and the audit rows of DM runs, are for admins only: there is no link from a
// Discord id to a web user. The API omits them unless asked, and is asked only for an admin.
async function seesDMs() {
  return (await signedInUser(getRequest().headers))?.role === 'admin'
}

async function dmQuery() {
  return (await seesDMs()) ? '?include_dm=true' : ''
}

// null on the sign-in page; the request middleware keeps everyone else out of the rest.
export const getUser = createServerFn().handler(async () => {
  const user = await signedInUser(getRequest().headers)
  return user && { id: user.id, name: user.name, email: user.email, role: (user.role ?? 'operator') as Role }
})

export const listThreads = createServerFn()
  .validator(
    z.object({
      q: z.string().max(200).optional(),
      source: z.enum(['all', 'web', 'discord', 'other']).default('all'),
      page: z.number().int().min(1).default(1),
      perPage: z.number().int().min(1).max(100).default(25),
      // Sidebar: only web threads this person owns (admins still see everyone's when unset).
      mine: z.boolean().optional(),
    }),
  )
  .handler(async ({ data }) => {
    const user = await signedInUser(getRequest().headers)
    const query = new URLSearchParams({
      source: data.source,
      page: String(data.page),
      per_page: String(data.perPage),
    })
    if (data.q) query.set('q', data.q)
    if (await seesDMs()) query.set('include_dm', 'true')
    // Recent sidebar: operators only see their own web chats (and unowned ones). History omits `mine`.
    if (data.mine && user && user.role !== 'admin') query.set('actor', `user:${user.email}`)
    const page = await agentJson<{ threads: Array<Thread>; total: number; pages: number }>(`/threads?${query}`)
    return { threads: page.threads, total: page.total, pages: page.pages }
  })

export const getThread = createServerFn()
  .validator(z.object({ threadId: z.string().min(1).max(100) }))
  .handler(async ({ data }) => {
    try {
      return await agentJson<{
        messages: Array<TranscriptMessage>
        awaiting_approval: Array<string>
        running: boolean
        actor: string
      }>(`/threads/${encodeURIComponent(data.threadId)}${await dmQuery()}`)
    } catch (error) {
      if (error instanceof AgentApiError && error.status === 404) return null
      throw error
    }
  })

// The chat's Stop: closing the response leaves the run going, so this stops it (and anything queued behind it).
export const stopRun = createServerFn({ method: 'POST' })
  .validator(z.object({ threadId: z.string().regex(WEB_THREAD) }))
  .handler(async ({ data }) => {
    await requireChatOwner(data.threadId)
    return agentJson<{ stopped: number }>(`/threads/${encodeURIComponent(data.threadId)}/run`, { method: 'DELETE' })
  })

// Approve or reject what a run holds on a thread the web shows read-only, from its transcript. Any role may decide,
// as in the chat; a Discord DM's, like its transcript, only an admin. The run goes on as the run it paused.
export const decideHeld = createServerFn({ method: 'POST' })
  .validator(z.object({ threadId: z.string().min(1).max(100), decisions: z.record(z.string().min(1).max(200), z.boolean()) }))
  .handler(async ({ data }) => {
    const user = await signedInUser(getRequest().headers)
    if (!user) {
      setResponseStatus(401)
      throw new Error('Sign in first.')
    }
    const who = { actor: `user:${user.email}`, operator: operator(user) }
    return { error: await decide(data.threadId, data.decisions, who, user.role === 'admin') }
  })

export const listTools = createServerFn().handler(
  async () => (await agentJson<{ tools: Array<AgentTool> }>('/tools')).tools,
)

export const getDigest = createServerFn()
  .validator(z.object({ kind: z.enum(['daily', 'weekly']) }))
  .handler(async ({ data }) => {
    try {
      return await agentJson<{ kind: string; generated_at: string; body: string }>(`/digest/${data.kind}`)
    } catch (error) {
      return { error: (error as Error).message }
    }
  })

export const listNodes = createServerFn().handler(
  async () => (await agentJson<{ nodes: Array<AgentNode> }>('/nodes')).nodes,
)

export const listSchedules = createServerFn().handler(async () =>
  agentJson<{ schedules: Array<Schedule>; waiting: Array<InboxEvent> }>(`/schedules${await dmQuery()}`),
)

export const listContainers = createServerFn().handler(
  async () => (await agentJson<{ containers: Array<{ name: string; state: string; status: string }> }>('/containers')).containers,
)

export type ClusterStatus = {
  checked_at: string
  nodes: Array<AgentNode>
  nodes_down: Array<string>
  containers: Array<{ name: string; node: string | null; state: string; status: string }>
  containers_down: Array<string>
  endpoints: Array<{ name: string; url: string; reachable: boolean }>
  endpoints_down: Array<string>
}

export const getStatus = createServerFn().handler(async () => agentJson<ClusterStatus>('/status'))

// Mains and battery from the power service, through the agent API.
export const getPower = createServerFn().handler(async () => agentJson<PowerState>('/power'))

export const getPolicy = createServerFn().handler(async () => agentJson<Policy>('/policy'))

// Writes the mode into policy.toml; the agent uses it from its next step. Admins only, but anyone may stop (observe).
export const setPolicyMode = createServerFn({ method: 'POST' })
  .validator(z.object({ mode: z.enum(MODES) }))
  .handler(async ({ data }) => {
    const user = await allowed(modePermission(data.mode))
    return agentJson<Policy>('/policy/mode', {
      method: 'PUT',
      body: JSON.stringify(data),
      headers: { 'X-Operator': operator(user) },
    })
  })

export const getHalt = createServerFn().handler(async () => agentJson<Halt>('/halt'))

// Halts every run of the agent, or lifts the halt. Admins only.
export const setHalt = createServerFn({ method: 'POST' })
  .validator(z.object({ halted: z.boolean() }))
  .handler(async ({ data }) => {
    const user = await allowed({ policy: ['halt'] })
    return agentJson<Halt>('/halt', { method: data.halted ? 'POST' : 'DELETE', headers: { 'X-Operator': operator(user) } })
  })

// Newest first; one thread's entries when threadId is given.
export const listAudit = createServerFn()
  .validator(z.object({ threadId: z.string().min(1).max(100).optional(), limit: z.number().int().min(1).max(1000).default(500) }))
  .handler(async ({ data }) => {
    const query = new URLSearchParams({ limit: String(data.limit) })
    if (data.threadId) query.set('thread_id', data.threadId)
    if (await seesDMs()) query.set('include_dm', 'true')
    return (await agentJson<{ entries: Array<AuditEntry> }>(`/audit?${query}`)).entries
  })

// Oldest first, as the API gives them.
export const listEvents = createServerFn()
  .validator(z.object({ hours: z.number().int().min(1).max(24 * 30).default(24) }))
  .handler(async ({ data }) => (await agentJson<{ events: Array<AgentEvent> }>(`/events?hours=${data.hours}`)).events)

// shadcn's sidebar remembers its state in this cookie; reading it here keeps a reload from reopening it.
export const sidebarOpen = createIsomorphicFn()
  .server(() => getCookie('sidebar_state') !== 'false')
  .client(() => !document.cookie.includes('sidebar_state=false'))

// --- Users: Better Auth's admin API, called as the signed-in admin. It checks the role again. ---

async function asAdmin<T>(permission: 'list' | 'create' | 'set-role' | 'set-password' | 'delete', call: (headers: Headers) => Promise<T>) {
  const user = await allowed({ user: [permission] })
  try {
    return { user, result: await call(getRequest().headers) }
  } catch (error) {
    if (!(error instanceof APIError)) throw error
    setResponseStatus(error.statusCode)
    throw new Error(error.message)
  }
}

export type User = { id: string; name: string; email: string; role: Role; createdAt: string }

export const listUsers = createServerFn().handler(async () => {
  const { result } = await asAdmin('list', (headers) => auth.api.listUsers({ headers, query: { limit: 1000, sortBy: 'createdAt' } }))
  return result.users.map((u): User => ({ id: u.id, name: u.name, email: u.email, role: (u.role ?? 'operator') as Role, createdAt: new Date(u.createdAt).toISOString() }))
})

const UserId = z.string().min(1).max(100)

export const createUser = createServerFn({ method: 'POST' })
  .validator(z.object({ name: z.string().trim().min(1).max(100), email: z.email().max(200), password: Password, role: z.enum(ROLES) }))
  .handler(async ({ data }) => {
    await asAdmin('create', (headers) => auth.api.createUser({ headers, body: data }))
  })

export const setUserRole = createServerFn({ method: 'POST' })
  .validator(z.object({ userId: UserId, role: z.enum(ROLES) }))
  .handler(async ({ data }) => {
    await asAdmin('set-role', (headers) => auth.api.setRole({ headers, body: data }))
  })

// Signs the person out everywhere, unless it is your own password.
export const setUserPassword = createServerFn({ method: 'POST' })
  .validator(z.object({ userId: UserId, newPassword: Password }))
  .handler(async ({ data }) => {
    const { user } = await asAdmin('set-password', (headers) => auth.api.setUserPassword({ headers, body: data }))
    if (data.userId !== user.id) {
      await auth.api.revokeUserSessions({ headers: getRequest().headers, body: { userId: data.userId } })
    }
  })

export const removeUser = createServerFn({ method: 'POST' })
  .validator(z.object({ userId: UserId }))
  .handler(async ({ data }) => {
    await asAdmin('delete', (headers) => auth.api.removeUser({ headers, body: data }))
  })
