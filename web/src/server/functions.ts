import { createIsomorphicFn, createServerFn } from '@tanstack/react-start'
import { getCookie } from '@tanstack/react-start/server'
import { z } from 'zod'
import type { AgentTool, Thread, TranscriptMessage } from '@/lib/transcript'
import { sourceOf } from '@/lib/transcript'
import type { AgentNode } from '@/components/node-table'
import type { PowerState } from '@/components/power-card'
import { MODES } from '@/lib/policy'
import type { AgentEvent, AuditEntry, Policy } from '@/lib/policy'
import { AgentApiError, agentJson } from './agent-api.server'

export const listThreads = createServerFn()
  .validator(
    z.object({
      q: z.string().max(200).optional(),
      source: z.enum(['all', 'web', 'discord', 'other']).default('all'),
      page: z.number().int().min(1).default(1),
      perPage: z.number().int().min(1).max(100).default(25),
    }),
  )
  .handler(async ({ data }) => {
    const { threads } = await agentJson<{ threads: Array<Thread> }>('/threads')
    const q = data.q?.toLowerCase()
    const matching = threads.filter(
      (t) =>
        (data.source === 'all' || sourceOf(t.thread_id) === data.source) &&
        (!q || t.title.toLowerCase().includes(q) || t.thread_id.includes(q)),
    )
    const start = (data.page - 1) * data.perPage
    return {
      threads: matching.slice(start, start + data.perPage),
      total: matching.length,
      pages: Math.max(1, Math.ceil(matching.length / data.perPage)),
    }
  })

export const getThread = createServerFn()
  .validator(z.object({ threadId: z.string().min(1).max(100) }))
  .handler(async ({ data }) => {
    try {
      return await agentJson<{ messages: Array<TranscriptMessage>; awaiting_approval: Array<string> }>(
        `/threads/${encodeURIComponent(data.threadId)}`,
      )
    } catch (error) {
      if (error instanceof AgentApiError && error.status === 404) return null
      throw error
    }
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

// Writes the mode into policy.toml; the agent uses it from its next step.
export const setPolicyMode = createServerFn({ method: 'POST' })
  .validator(z.object({ mode: z.enum(MODES) }))
  .handler(async ({ data }) => agentJson<Policy>('/policy/mode', { method: 'PUT', body: JSON.stringify(data) }))

// Newest first; one thread's entries when threadId is given.
export const listAudit = createServerFn()
  .validator(z.object({ threadId: z.string().min(1).max(100).optional(), limit: z.number().int().min(1).max(1000).default(500) }))
  .handler(async ({ data }) => {
    const query = new URLSearchParams({ limit: String(data.limit) })
    if (data.threadId) query.set('thread_id', data.threadId)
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
