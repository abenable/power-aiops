import type { UIMessage, UIMessageStreamWriter } from 'ai'
import { createUIMessageStream, createUIMessageStreamResponse } from 'ai'
import { z } from 'zod'
import { COMMANDS, parseCommand } from '@/lib/commands'
import { WEB_THREAD } from '@/lib/transcript'
import { agentFetch, agentJson } from './agent-api.server'

type Writer = UIMessageStreamWriter<UIMessage>

// The tool list is not the browser's to choose (an older tab may still send one; it is dropped here).
export const ChatRequest = z.object({
  id: z.string().regex(WEB_THREAD),
  messages: z.array(z.custom<UIMessage>((m) => typeof m === 'object' && m !== null)).min(1).max(500),
})

type Chat = z.infer<typeof ChatRequest>

// Who the run is for (`user:<email>`), and who decided, for the audit log (`email (role)`). Both from the session.
export type Who = { actor: string; operator: string }

const Decided = z.object({
  type: z.literal('dynamic-tool'),
  toolCallId: z.string(),
  state: z.literal('approval-responded'),
  approval: z.object({ id: z.string(), approved: z.boolean() }),
})

// Commands the web server runs itself (the rest of the tool calls belong to the agent).
const Approved = z.object({
  type: z.literal('dynamic-tool'),
  toolCallId: z.string(),
  toolName: z.enum(['status', 'nodes', 'containers', 'watch', 'unwatch']),
  state: z.literal('approval-responded'),
  input: z.object({ container: z.string().min(1).max(200).optional() }),
  approval: z.object({ id: z.string(), approved: z.boolean() }),
})

function say(writer: Writer, text: string) {
  const id = crypto.randomUUID()
  writer.write({ type: 'text-start', id })
  writer.write({ type: 'text-delta', id, delta: text })
  writer.write({ type: 'text-end', id })
}

function askFirst(writer: Writer, name: string, input: Record<string, unknown>) {
  const toolCallId = crypto.randomUUID()
  writer.write({ type: 'tool-input-available', toolCallId, toolName: name, input, dynamic: true })
  writer.write({ type: 'tool-approval-request', approvalId: toolCallId, toolCallId })
}

async function* serverSentEvents(body: ReadableStream<Uint8Array>) {
  const decoder = new TextDecoder()
  let buffer = ''
  for await (const bytes of body) {
    buffer += decoder.decode(bytes, { stream: true })
    let end: number
    while ((end = buffer.indexOf('\n\n')) !== -1) {
      const frame = buffer.slice(0, end)
      buffer = buffer.slice(end + 2)
      const event = /^event: (.*)$/m.exec(frame)?.[1]
      const data = /^data: (.*)$/m.exec(frame)?.[1]
      if (!event || !data) continue
      try {
        yield { event, data: JSON.parse(data) }
      } catch {
        // A truncated or malformed agent frame: skip it rather than aborting the whole stream.
      }
    }
  }
}

// The policy decides what waits for a person, as it does for Discord: the run pauses at an action it holds,
// and the person approves or rejects it here. The run is the signed-in user's, on the `web` surface.
async function runAgent(
  writer: Writer,
  body: { thread_id: string; question?: string; report?: string; decisions?: Record<string, boolean> },
  signal: AbortSignal,
  who: Who,
) {
  // The signal ends this response only: the run belongs to the thread and goes on (the Stop button stops it).
  const response = await agentFetch('/investigate/stream', {
    method: 'POST',
    body: JSON.stringify({ ...body, actor: who.actor, surface: 'web' }),
    signal,
    // Who decided, for the audit log; set only when resuming with decisions.
    headers: body.decisions ? { 'X-Operator': who.operator } : undefined,
  })
  await relay(writer, response.body!, body.decisions)
}

// The agent's events as chat parts; a call rejected in this request shows as denied.
async function relay(writer: Writer, body: ReadableStream<Uint8Array>, decisions?: Record<string, boolean>) {
  const denied = new Set(Object.entries(decisions ?? {}).flatMap(([id, ok]) => (ok ? [] : [id])))
  let open: string | null = null
  const close = () => {
    if (open) writer.write({ type: 'text-end', id: open })
    open = null
  }
  for await (const { event, data } of serverSentEvents(body)) {
    if (event === 'token') {
      const id = data.id ?? 'answer'
      if (open !== id) {
        close()
        open = id
        writer.write({ type: 'text-start', id })
      }
      writer.write({ type: 'text-delta', id, delta: data.text })
    } else if (event === 'tool_call') {
      close()
      writer.write({ type: 'tool-input-available', toolCallId: data.id, toolName: data.name, input: data.args, dynamic: true })
    } else if (event === 'tool_result') {
      writer.write(
        denied.has(data.id)
          ? { type: 'tool-output-denied', toolCallId: data.id }
          : data.status === 'error'
          ? { type: 'tool-output-error', toolCallId: data.id, errorText: data.content, dynamic: true }
          : { type: 'tool-output-available', toolCallId: data.id, output: data.content, dynamic: true },
      )
    } else if (event === 'approval_required') {
      close()
      for (const call of data.tool_calls) {
        // An action carries the policy's verdict; it rides along as the approval's descriptor.
        writer.write({ type: 'tool-approval-request', approvalId: call.id, toolCallId: call.id, approvalDescriptor: call.policy })
      }
    } else if (event === 'error') {
      close()
      throw new Error(data.message)
    }
  }
  close()
}

// A decision on what a run holds on a thread the web shows as a transcript only (an incident, a goal check, a report,
// a Discord DM, or a background run of one): the request the chat sends, read to the end. The run's error, if any.
// `includeDm` for an admin only: without it the API answers a DM with 404, as it does for its transcript.
export async function decide(threadId: string, decisions: Record<string, boolean>, who: Who, includeDm: boolean) {
  const response = await agentFetch(`/investigate/stream${includeDm ? '?include_dm=true' : ''}`, {
    method: 'POST',
    body: JSON.stringify({ thread_id: threadId, decisions, actor: who.actor, surface: 'web' }),
    headers: { 'X-Operator': who.operator },
  })
  for await (const { event, data } of serverSentEvents(response.body!)) {
    if (event === 'error') return String(data.message)
  }
  return null
}

// Follows the run in flight on a thread, from its start, for a tab that opened while it runs. 204: none is.
export async function resumeResponse(threadId: string, signal: AbortSignal): Promise<Response> {
  const response = await agentFetch(`/threads/${encodeURIComponent(threadId)}/stream`, { signal })
  if (response.status === 204) return new Response(null, { status: 204 })
  const stream = createUIMessageStream({
    execute: async ({ writer }) => {
      writer.write({ type: 'start' })
      await relay(writer, response.body!)
      writer.write({ type: 'finish' })
    },
    onError: (error) => (error instanceof Error ? error.message : String(error)),
  })
  return createUIMessageStreamResponse({ stream })
}

type Status = {
  nodes?: Array<{ name: string; down: boolean }>
  nodes_down?: Array<string>
  containers: Array<{ name: string; node?: string | null; state: string; status: string; image: string }>
  containers_down: Array<string>
  endpoints: Array<{ name: string; url: string; reachable: boolean }>
  endpoints_down: Array<string>
}

async function runCommand(writer: Writer, name: string, arg: string, chat: Chat, signal: AbortSignal, who: Who) {
  const code = (items: Array<string>) => items.map((i) => `\`${i}\``).join(', ')
  switch (name) {
    case 'status':
    case 'nodes':
    case 'containers':
      askFirst(writer, name, {})
      return
    case 'watchlist': {
      const { containers } = await agentJson<{ containers: Array<string> }>('/watchlist')
      say(writer, containers.length ? `**Watched containers:** ${code(containers)}` : 'No containers are pinned. Use `/watch <container>`.')
      return
    }
    case 'report': {
      if (!arg) return say(writer, 'Which service? Try `/report <service>`.')
      // Through the agent, like any question: an action it wants to take waits as the policy says.
      await runAgent(writer, { thread_id: chat.id, report: arg }, signal, who)
      return
    }
    case 'digest': {
      const kind = arg || 'daily'
      if (kind !== 'daily' && kind !== 'weekly') return say(writer, 'Use `/digest daily` or `/digest weekly`.')
      const { body } = await agentJson<{ body: string }>(`/digest/${kind}`)
      say(writer, body)
      return
    }
    case 'watch':
    case 'unwatch': {
      if (!arg) return say(writer, `Which container? Try \`/${name} <container>\`.`)
      askFirst(writer, name, { container: arg })
      return
    }
    default:
      say(
        writer,
        ['**Commands**', ...COMMANDS.map((c) => `- \`${c.usage}\`: ${c.description}`), '', 'Anything else goes to the agent as a question.'].join('\n'),
      )
  }
}

async function runLocal(name: z.infer<typeof Approved>['toolName'], container?: string) {
  if (name === 'status') return agentJson<Status>('/status')
  if (name === 'containers') return agentJson('/containers')
  if (name === 'nodes') return agentJson('/nodes')
  if (!container) throw new Error('No container was given.')
  return name === 'watch'
    ? agentJson('/watchlist', { method: 'POST', body: JSON.stringify({ container }) })
    : agentJson(`/watchlist/${encodeURIComponent(container)}`, { method: 'DELETE' })
}

function statusLine(status: Status) {
  const down = [...(status.nodes_down ?? []), ...status.containers_down, ...status.endpoints_down]
  const nodes = status.nodes?.length ? `${status.nodes.length} nodes, ` : ''
  return down.length
    ? `**${down.length} down:** ${down.map((i) => `\`${i}\``).join(', ')}`
    : `All ${nodes}${status.containers.length} containers and ${status.endpoints.length} endpoints are up.`
}

async function resolveApprovals(writer: Writer, message: UIMessage, chat: Chat, signal: AbortSignal, who: Who) {
  const decisions: Record<string, boolean> = {}
  for (const part of message.parts) {
    const parsed = Approved.safeParse(part)
    if (!parsed.success) {
      const decided = Decided.safeParse(part)
      if (decided.success) decisions[decided.data.toolCallId] = decided.data.approval.approved
      continue
    }
    const { toolCallId, toolName, input, approval } = parsed.data
    if (!approval.approved) {
      writer.write({ type: 'tool-output-denied', toolCallId })
      continue
    }
    try {
      const output = await runLocal(toolName, input.container)
      writer.write({ type: 'tool-output-available', toolCallId, output, dynamic: true })
      if (toolName === 'status') say(writer, statusLine(output as Status))
    } catch (error) {
      writer.write({ type: 'tool-output-error', toolCallId, errorText: String((error as Error).message), dynamic: true })
    }
  }
  if (Object.keys(decisions).length) {
    await runAgent(writer, { thread_id: chat.id, decisions }, signal, who)
  }
}

export function chatResponse(chat: Chat, signal: AbortSignal, who: Who): Response {
  const { id, messages } = chat
  const last = messages[messages.length - 1]
  const stream = createUIMessageStream({
    // Lets an approval's follow-up continue the assistant message that asked, instead of starting a new one.
    originalMessages: messages,
    execute: async ({ writer }) => {
      writer.write({ type: 'start' })
      if (last.role === 'assistant') {
        await resolveApprovals(writer, last, chat, signal, who)
      } else {
        const text = last.parts.flatMap((p) => (p.type === 'text' ? [p.text] : [])).join('\n').trim()
        const command = parseCommand(text)
        if (command) await runCommand(writer, command.name, command.arg, chat, signal, who)
        else if (text) await runAgent(writer, { thread_id: id, question: text }, signal, who)
      }
      writer.write({ type: 'finish' })
    },
    onError: (error) => (error instanceof Error ? error.message : String(error)),
  })
  return createUIMessageStreamResponse({ stream })
}
