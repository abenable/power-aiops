import { useChat } from '@ai-sdk/react'
import { Link, getRouteApi, rootRouteId, useNavigate, useRouter } from '@tanstack/react-router'
import type { DynamicToolUIPart, UIMessage } from 'ai'
import { DefaultChatTransport, lastAssistantMessageIsCompleteWithApprovalResponses } from 'ai'
import { BotIcon, CheckIcon, FileTextIcon, RotateCwIcon, ShieldXIcon, SparklesIcon, UserIcon, WrenchIcon, XIcon } from 'lucide-react'
import { Fragment, useEffect, useRef, useState } from 'react'
import {
  Confirmation,
  ConfirmationAccepted,
  ConfirmationAction,
  ConfirmationActions,
  ConfirmationRejected,
  ConfirmationRequest,
  ConfirmationTitle,
} from '@/components/ai-elements/confirmation'
import { Conversation, ConversationContent, ConversationScrollButton } from '@/components/ai-elements/conversation'
import { Message, MessageContent, MessageResponse } from '@/components/ai-elements/message'
import {
  PromptInput,
  PromptInputBody,
  PromptInputButton,
  PromptInputFooter,
  PromptInputProvider,
  PromptInputSubmit,
  PromptInputTextarea,
  PromptInputTools,
  usePromptInputController,
} from '@/components/ai-elements/prompt-input'
import { Shimmer } from '@/components/ai-elements/shimmer'
import { Suggestion } from '@/components/ai-elements/suggestion'
import { Tool, ToolContent, ToolHeader, ToolInput, ToolOutput } from '@/components/ai-elements/tool'
import type { AgentNode } from '@/components/node-table'
import { NodeTable } from '@/components/node-table'
import { PageHeader } from '@/components/page-header'
import { Alert, AlertAction, AlertDescription, AlertTitle } from '@/components/ui/alert'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { Avatar, AvatarFallback } from '@/components/ui/avatar'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Command, CommandGroup, CommandItem, CommandList } from '@/components/ui/command'
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuGroup,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { Empty, EmptyContent, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from '@/components/ui/empty'
import { Kbd } from '@/components/ui/kbd'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { COMMANDS, parseCommand } from '@/lib/commands'
import { MODE_INFO } from '@/lib/policy'
import type { AgentTool } from '@/lib/transcript'
import { cn } from '@/lib/utils'
import { stopRun } from '@/server/functions'

const root = getRouteApi('__root__')

const SUGGESTIONS = [
  'What is down right now?',
  'Why did a container restart recently?',
  'Is any node throttling or under-voltage?',
  '/status',
]

type Container = { name: string; node?: string | null; state: string; status: string; image?: string; criticality?: string | null }

function ContainerTable({ containers }: { containers: Array<Container> }) {
  // On a cluster the agent names containers node/name; the Node column carries the prefix instead.
  const byNode = containers.some((c) => c.node)
  const labelled = containers.some((c) => c.criticality)
  return (
    <Table>
      <caption className="sr-only">Containers and their state</caption>
      <TableHeader>
        <TableRow>
          {byNode && <TableHead scope="col">Node</TableHead>}
          <TableHead scope="col">Container</TableHead>
          <TableHead scope="col">State</TableHead>
          <TableHead scope="col">Status</TableHead>
          {labelled && <TableHead scope="col">Criticality</TableHead>}
        </TableRow>
      </TableHeader>
      <TableBody>
        {containers.map((c) => (
          <TableRow key={c.name}>
            {byNode && <TableCell className="font-mono text-muted-foreground">{c.node}</TableCell>}
            <TableCell className="font-mono">{c.node ? c.name.slice(c.node.length + 1) : c.name}</TableCell>
            <TableCell className={c.state === 'running' ? undefined : 'text-destructive'}>{c.state}</TableCell>
            <TableCell className="text-muted-foreground">{c.status}</TableCell>
            {labelled && <TableCell>{c.criticality && <Badge variant="outline">{c.criticality}</Badge>}</TableCell>}
          </TableRow>
        ))}
      </TableBody>
    </Table>
  )
}

function output(part: DynamicToolUIPart) {
  if (part.state !== 'output-available') return undefined
  const value = part.output as { containers?: Array<Container>; nodes?: Array<AgentNode> } | string
  if (typeof value === 'object') {
    const nodes = Array.isArray(value.nodes) && value.nodes.length > 0 ? <NodeTable nodes={value.nodes} /> : null
    const containers =
      Array.isArray(value.containers) && typeof value.containers[0] === 'object' ? <ContainerTable containers={value.containers} /> : null
    if (nodes || containers) return <div className="flex flex-col gap-4">{nodes}{containers}</div>
  }
  return typeof value === 'string' ? <pre className="p-3 font-mono whitespace-pre-wrap">{value}</pre> : value
}

type Approve = (response: { id: string; approved: boolean }) => void

// The thread's first question that isn't a /command.
export const threadTitle = (messages: Array<UIMessage>) =>
  messages
    .filter((m) => m.role === 'user')
    .flatMap((m) => m.parts.flatMap((p) => (p.type === 'text' ? [p.text] : [])))
    .find((text) => !parseCommand(text))

const hasContent = (m: UIMessage) => m.parts.some((p) => (p.type === 'text' && p.text) || p.type === 'dynamic-tool')

// What a tool does, as far as the API says; undefined for a tool it doesn't list.
type Kind = (toolName: string) => 'read' | 'action' | undefined

function ask(part: DynamicToolUIPart, kind: Kind) {
  const input = part.input as { container?: string; cpus?: number | string } | undefined
  const container = <code className="font-mono">{input?.container}</code>
  if (part.toolName === 'watch') return <>Pin {container} into monitoring? Status updates will include it.</>
  if (part.toolName === 'unwatch') return <>Stop watching {container}? It drops out of status updates.</>
  if (part.toolName === 'status') return <>Check the health of every node, container and endpoint?</>
  if (part.toolName === 'containers') return <>List every container and its state?</>
  if (part.toolName === 'nodes') return <>Check the health of every node?</>
  if (part.toolName === 'restart_container') return <>Restart {container}? This can't be undone: work in progress inside it is lost.</>
  if (part.toolName === 'pause_container') return <>Pause {container}? You can resume it later.</>
  if (part.toolName === 'unpause_container') return <>Resume {container}? You can pause it again later.</>
  if (part.toolName === 'stop_container') return <>Stop {container}? This can't be undone: work in progress inside it is lost.</>
  if (part.toolName === 'start_container') return <>Start {container}? You can stop it again later.</>
  if (part.toolName === 'set_cpu_limit') {
    const cpus = Number(input?.cpus)
    return cpus > 0 ? (
      <>Cap {container} at {cpus} CPUs? You can change or lift the cap later.</>
    ) : (
      <>Lift the CPU cap on {container}? You can set it again later.</>
    )
  }
  return (
    <>
      Run <code className="font-mono">{part.toolName}</code>?{kind(part.toolName) === 'read' && ' It only reads.'}
    </>
  )
}

// The API writes names in backticks, e.g. "`restart_container` on `pi1/web` is in observe mode".
const withCode = (text: string) =>
  text.split('`').map((s, i) => (i % 2 ? <code key={i} className="font-mono">{s}</code> : s))

// The policy's verdict on an action, sent with its approval request. Reads, and threads reloaded from history, have none.
function PolicyNote({ part }: { part: DynamicToolUIPart }) {
  const policy = part.approval?.descriptor as { verdict?: string; reason?: unknown } | undefined
  if (typeof policy?.reason !== 'string') return null
  const refuse = policy.verdict === 'refuse'
  return (
    <p className={cn('text-xs', refuse ? 'text-destructive' : 'text-muted-foreground')}>
      Policy: {withCode(policy.reason)}.{refuse && ' The policy will refuse it even if you approve.'}
    </p>
  )
}

const REFUSED = 'Refused by the operating policy: '

// The policy's reason when it refused a call, from the tool error the agent records.
const refusalOf = (part: DynamicToolUIPart) =>
  part.state === 'output-error' && part.errorText.startsWith(REFUSED)
    ? part.errorText.slice(REFUSED.length).split('. The action did not run')[0]
    : null

function Outcome({ part, kind }: { part: DynamicToolUIPart; kind: Kind }) {
  const refused = refusalOf(part)
  if (refused != null) {
    return (
      <p className="flex flex-wrap items-center gap-2 text-sm text-muted-foreground">
        <Badge variant="destructive">
          <ShieldXIcon /> Refused by the policy
        </Badge>
        <span>{withCode(refused)}.</span>
      </p>
    )
  }
  if (part.state === 'output-available' && kind(part.toolName) === 'action') {
    return (
      <Badge variant="secondary">
        <CheckIcon /> Ran
      </Badge>
    )
  }
  return null
}

function ToolPart({ part, onApprove, kind }: { part: DynamicToolUIPart; onApprove: Approve; kind: Kind }) {
  return (
    <>
      <Confirmation approval={part.approval} state={part.state}>
        <ConfirmationTitle>{ask(part, kind)}</ConfirmationTitle>
        <ConfirmationRequest>
          <PolicyNote part={part} />
          <ConfirmationActions>
            <ConfirmationAction variant="outline" onClick={() => onApprove({ id: part.approval!.id, approved: false })}>
              Deny
            </ConfirmationAction>
            <ConfirmationAction onClick={() => onApprove({ id: part.approval!.id, approved: true })}>
              Approve
            </ConfirmationAction>
          </ConfirmationActions>
        </ConfirmationRequest>
        <ConfirmationAccepted>
          <span className="flex items-center gap-2 text-sm text-muted-foreground">
            <CheckIcon className="size-4" /> Approved
          </span>
        </ConfirmationAccepted>
        <ConfirmationRejected>
          <span className="flex items-center gap-2 text-sm text-muted-foreground">
            <XIcon className="size-4" /> Denied, not run
          </span>
        </ConfirmationRejected>
      </Confirmation>
      <Outcome part={part} kind={kind} />
      {part.state !== 'approval-requested' && part.state !== 'output-denied' && (
        // A refusal's reason is shown above, so only other errors open the details.
        <Tool defaultOpen={part.state === 'output-error' && refusalOf(part) == null}>
          <ToolHeader type="dynamic-tool" toolName={part.toolName} state={part.state} />
          <ToolContent>
            {part.input != null && Object.keys(part.input).length > 0 ? <ToolInput input={part.input} /> : null}
            <ToolOutput output={output(part)} errorText={part.state === 'output-error' ? part.errorText : undefined} />
          </ToolContent>
        </Tool>
      )}
    </>
  )
}

function RoleAvatar({ role }: { role: UIMessage['role'] }) {
  return (
    <Avatar className={cn(role === 'user' && 'mt-1.5')}>
      <AvatarFallback>{role === 'user' ? <UserIcon className="size-4" /> : <BotIcon className="size-4" />}</AvatarFallback>
    </Avatar>
  )
}

function ChatMessage({
  message,
  animating,
  onApprove,
  kind,
}: {
  message: UIMessage
  animating: boolean
  onApprove: Approve
  kind: Kind
}) {
  return (
    <div className={cn('flex items-start gap-3', message.role === 'user' && 'flex-row-reverse')}>
      <RoleAvatar role={message.role} />
      <Message from={message.role} className="min-w-0">
      <MessageContent>
        <span className="sr-only">{message.role === 'user' ? 'You said:' : 'Power-Aware AIOps Agent said:'}</span>
        {message.parts.map((part, i) => {
          if (part.type === 'text') {
            return message.role === 'user' ? (
              <p key={i} className="whitespace-pre-wrap">
                {part.text}
              </p>
            ) : (
              <MessageResponse key={i} isAnimating={animating}>
                {part.text}
              </MessageResponse>
            )
          }
          if (part.type === 'dynamic-tool') return <ToolPart key={part.toolCallId} part={part} onApprove={onApprove} kind={kind} />
          return null
        })}
      </MessageContent>
      </Message>
    </div>
  )
}

const commandMatches = (typed: string) =>
  typed.startsWith('/') && !typed.includes(' ') ? COMMANDS.filter((c) => `/${c.name}`.startsWith(typed.toLowerCase())) : []

const completion = (c: (typeof COMMANDS)[number]) => (/[<[]/.test(c.usage) ? `/${c.name} ` : `/${c.name}`)

function CommandHints() {
  const { textInput } = usePromptInputController()
  const matches = commandMatches(textInput.value)
  if (!matches.length) return null
  return (
    <Command shouldFilter={false} className="mb-2 h-auto rounded-xl border animate-in fade-in-0 slide-in-from-bottom-1">
      <CommandList>
        <CommandGroup heading="Commands · Tab completes the first">
          {matches.map((c) => (
            <CommandItem
              key={c.name}
              value={c.name}
              onSelect={() => textInput.setInput(completion(c))}
            >
              <span className="font-mono">{c.usage}</span>
              <span className="truncate text-muted-foreground">{c.description}</span>
            </CommandItem>
          ))}
        </CommandGroup>
      </CommandList>
    </Command>
  )
}

// The hint list never takes focus (cmdk's root is tabIndex=-1), so Tab in the textarea is the keyboard path to it.
function MessageInput({ pending }: { pending: boolean }) {
  const { textInput } = usePromptInputController()
  return (
    <PromptInputTextarea
      aria-label="Message the Power-Aware AIOps Agent"
      placeholder={pending ? 'Approve or deny the pending tool calls first' : 'Ask about a container, or type / for commands'}
      maxLength={2000}
      onKeyDown={(e) => {
        if (e.key !== 'Tab' || e.shiftKey) return
        const typed = textInput.value
        const matches = commandMatches(typed)
        // An exact name wins, so "/watch" + Tab doesn't become "/watchlist".
        const pick = matches.find((c) => `/${c.name}` === typed.toLowerCase()) ?? matches[0]
        if (!pick || completion(pick) === typed) return
        e.preventDefault()
        textInput.setInput(completion(pick))
      }}
    />
  )
}

function Intro({ onPick, mode }: { onPick: (text: string) => void; mode?: { label: string; description: string } }) {
  return (
    <Empty className="min-h-[60dvh]">
      <EmptyHeader>
        <EmptyMedia variant="icon">
          <SparklesIcon />
        </EmptyMedia>
        <EmptyTitle className="font-heading text-3xl tracking-tight">
          <h2>Ask the Power-Aware AIOps Agent about the lab</h2>
        </EmptyTitle>
        <EmptyDescription>
          It reads Docker, Prometheus and Loki.{mode && ` Mode:\u00a0${mode.label}. ${mode.description}`} Type <Kbd>/</Kbd> for
          commands.
        </EmptyDescription>
      </EmptyHeader>
      <EmptyContent className="max-w-xl flex-row flex-wrap justify-center gap-2">
        {SUGGESTIONS.map((s) => (
          <Suggestion key={s} suggestion={s} onClick={onPick} />
        ))}
      </EmptyContent>
    </Empty>
  )
}

function ApprovalDialog({ pending, onApprove, kind }: { pending: Array<DynamicToolUIPart>; onApprove: Approve; kind: Kind }) {
  const key = pending.map((p) => p.toolCallId).join()
  const [dismissed, setDismissed] = useState('')
  const decide = (approved: boolean) => pending.forEach((p) => onApprove({ id: p.approval!.id, approved }))
  return (
    <AlertDialog open={pending.length > 0 && dismissed !== key} onOpenChange={(open) => !open && setDismissed(key)}>
      <AlertDialogContent className="sm:max-w-lg">
        <AlertDialogHeader>
          <AlertDialogTitle>
            Allow the Power-Aware AIOps Agent to run {pending.length === 1 ? 'this tool' : `these ${pending.length} tools`}?
          </AlertDialogTitle>
          <AlertDialogDescription>Nothing runs until you decide. You can also answer from the chat.</AlertDialogDescription>
        </AlertDialogHeader>
        <div className="flex max-h-[50dvh] flex-col gap-3 overflow-y-auto">
          {pending.map((part) => (
            <div key={part.toolCallId} className="flex flex-col gap-2 rounded-lg border bg-muted/40 p-3">
              <div className="flex items-center gap-2">
                <WrenchIcon className="size-4 shrink-0 text-muted-foreground" />
                <span className="text-sm">{ask(part, kind)}</span>
                <div className="ml-auto flex shrink-0 gap-2">
                  <Button size="sm" variant="outline" onClick={() => onApprove({ id: part.approval!.id, approved: false })}>
                    Deny
                  </Button>
                  <Button size="sm" onClick={() => onApprove({ id: part.approval!.id, approved: true })}>
                    Approve
                  </Button>
                </div>
              </div>
              <PolicyNote part={part} />
              {part.input != null && Object.keys(part.input).length > 0 ? (
                <pre className="overflow-x-auto font-mono text-xs text-muted-foreground">{JSON.stringify(part.input, null, 2)}</pre>
              ) : null}
            </div>
          ))}
        </div>
        {pending.length > 1 && (
          <AlertDialogFooter>
            <AlertDialogCancel onClick={() => decide(false)}>Deny all</AlertDialogCancel>
            <AlertDialogAction onClick={() => decide(true)}>Approve all</AlertDialogAction>
          </AlertDialogFooter>
        )}
      </AlertDialogContent>
    </AlertDialog>
  )
}

const BACKENDS = { docker: 'Docker', nodes: 'Nodes', prometheus: 'Prometheus', loki: 'Loki', power: 'Power', actions: 'Actions' } as const
// The tools turned off, not on: a tool the API offers later, like the actions when the mode is raised, starts on.
const TOOLS_OFF_KEY = 'power-aiops.tools-off'

function savedOff() {
  try {
    const saved = JSON.parse(localStorage.getItem(TOOLS_OFF_KEY) ?? '[]')
    if (Array.isArray(saved)) return new Set<string>(saved)
  } catch {}
  return new Set<string>()
}

function ToolsMenu({ tools, enabled, onChange }: { tools: Array<AgentTool>; enabled: Set<string>; onChange: (next: Set<string>) => void }) {
  const toggle = (name: string, on: boolean) => {
    const next = new Set(enabled)
    if (on) next.add(name)
    else next.delete(name)
    onChange(next)
  }
  const backends = (Object.keys(BACKENDS) as Array<keyof typeof BACKENDS>).filter((b) => tools.some((t) => t.backend === b))
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <PromptInputButton>
          <WrenchIcon />
          <span className="tabular-nums">
            Tools {enabled.size}/{tools.length}
          </span>
        </PromptInputButton>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="w-80">
        {backends.map((backend, i) => (
          <Fragment key={backend}>
            {i > 0 && <DropdownMenuSeparator />}
            <DropdownMenuGroup>
              <DropdownMenuLabel>{BACKENDS[backend]}</DropdownMenuLabel>
              {tools
                .filter((t) => t.backend === backend)
                .map((t) => (
                  <DropdownMenuCheckboxItem
                    key={t.name}
                    checked={enabled.has(t.name)}
                    onCheckedChange={(on) => toggle(t.name, on === true)}
                    onSelect={(e) => e.preventDefault()}
                  >
                    <span className="flex min-w-0 flex-col">
                      <span className="font-mono text-xs">{t.name}</span>
                      <span className="truncate text-xs text-muted-foreground">{t.description}</span>
                    </span>
                  </DropdownMenuCheckboxItem>
                ))}
            </DropdownMenuGroup>
          </Fragment>
        ))}
        <DropdownMenuSeparator />
        <DropdownMenuGroup>
          <DropdownMenuItem
            onSelect={(e) => {
              e.preventDefault()
              onChange(new Set(tools.map((t) => t.name)))
            }}
          >
            Enable all
          </DropdownMenuItem>
          <DropdownMenuItem
            onSelect={(e) => {
              e.preventDefault()
              onChange(new Set())
            }}
          >
            Disable all
          </DropdownMenuItem>
        </DropdownMenuGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

export function Chat({
  threadId,
  initialMessages,
  tools,
  ask,
  running = false,
}: {
  threadId: string
  initialMessages: Array<UIMessage>
  tools: Array<AgentTool> | null
  ask?: string
  running?: boolean
}) {
  const router = useRouter()
  const navigate = useNavigate()
  const { policy } = root.useLoaderData()
  const mode = policy ? MODE_INFO[policy.mode] : undefined
  const kind: Kind = (name) => {
    const tool = tools?.find((t) => t.name === name)
    if (policy?.actions?.[name] != null || tool?.backend === 'actions' || tool?.reversible != null) return 'action'
    return tool ? 'read' : undefined
  }
  // Follows the tool list the API offers now, so a change of mode adds or drops the actions.
  const [off, setOff] = useState(savedOff)
  const names = (tools ?? []).map((t) => t.name)
  const enabled = new Set(names.filter((n) => !off.has(n)))
  const setEnabled = (next: Set<string>) => {
    const nextOff = new Set([...off, ...names].filter((n) => !next.has(n)))
    setOff(nextOff)
    try {
      localStorage.setItem(TOOLS_OFF_KEY, JSON.stringify([...nextOff]))
    } catch {}
  }
  const enabledRef = useRef(enabled)
  enabledRef.current = enabled
  const [transport] = useState(
    () =>
      new DefaultChatTransport({
        api: '/api/chat',
        body: () => ({ tools: [...enabledRef.current] }),
      }),
  )
  const { messages, sendMessage, status, stop, error, regenerate, addToolApprovalResponse } = useChat({
    id: threadId,
    messages: initialMessages,
    transport,
    // Rejoins a run that was still going when the page loaded: GET /api/chat/<id>/stream.
    resume: running,
    sendAutomaticallyWhen: lastAssistantMessageIsCompleteWithApprovalResponses,
    // A thread's first answer is what puts it in the sidebar; later turns don't change the list.
    onFinish: ({ messages: all }) => {
      if (all.filter((m) => m.role === 'user').length === 1) {
        router.invalidate({ filter: (match) => match.routeId === rootRouteId })
      }
    },
  })
  const send = (text: string) => sendMessage({ text })
  const asked = useRef(false)
  useEffect(() => {
    if (!ask || asked.current) return
    asked.current = true
    if (tools && initialMessages.length === 0) send(ask)
    navigate({ to: '/c/$threadId', params: { threadId }, search: {}, replace: true })
  }, [ask])
  const shown = messages.filter((m) => m.role === 'user' || hasContent(m))
  const last = messages.at(-1)
  const thinking =
    (status === 'submitted' || status === 'streaming') && !(last?.role === 'assistant' && hasContent(last))
  const pending =
    last?.role === 'assistant'
      ? last.parts.filter((p): p is DynamicToolUIPart => p.type === 'dynamic-tool' && p.state === 'approval-requested')
      : []
  const title = threadTitle(messages)

  return (
    <div className="flex h-dvh flex-col">
      <PageHeader crumbs={[{ label: 'Chat', link: { to: '/chat' } }, { label: title ?? 'New conversation' }]}>
        {messages.length > 0 && (
          <Button asChild variant="ghost" size="sm">
            <Link to="/transcripts/$threadId" params={{ threadId }}>
              <FileTextIcon data-icon="inline-start" />
              Transcript
            </Link>
          </Button>
        )}
      </PageHeader>
      <h1 className="sr-only">{title ?? 'New conversation'}</h1>
      {/* role="log" is a live region: busy while streaming so the answer is read once, not token by token. */}
      <Conversation aria-busy={status === 'submitted' || status === 'streaming'}>
        <ConversationContent className="mx-auto w-full max-w-3xl">
          {messages.length === 0 ? (
            <Intro onPick={(text) => tools && send(text)} mode={mode} />
          ) : (
            shown.map((message) => (
              <ChatMessage
                key={message.id}
                message={message}
                animating={status === 'streaming' && message === last}
                onApprove={addToolApprovalResponse}
                kind={kind}
              />
            ))
          )}
          {thinking && (
            <div className="flex items-start gap-3">
              <RoleAvatar role="assistant" />
              <Shimmer className="mt-1.5 text-sm">Investigating…</Shimmer>
            </div>
          )}
          {error && (
            <Alert variant="destructive">
              <AlertTitle>The agent couldn't answer</AlertTitle>
              <AlertDescription>{error.message}</AlertDescription>
              <AlertAction>
                <Button variant="outline" size="sm" onClick={() => regenerate()}>
                  <RotateCwIcon data-icon="inline-start" />
                  Retry
                </Button>
              </AlertAction>
            </Alert>
          )}
        </ConversationContent>
        <ConversationScrollButton />
      </Conversation>
      <ApprovalDialog pending={pending} onApprove={addToolApprovalResponse} kind={kind} />
      <div className="mx-auto w-full max-w-3xl px-4 pb-4">
        {!tools && (
          <Alert variant="destructive" className="mb-3">
            <AlertTitle>The agent API can't ask before running tools</AlertTitle>
            <AlertDescription>
              It is older than this web app, so the chat won't send anything. Restart it with{' '}
              <code className="font-mono">uv run python -m agent api --host 127.0.0.1</code>.
            </AlertDescription>
          </Alert>
        )}
        <PromptInputProvider>
          <CommandHints />
          <PromptInput
            onSubmit={({ text }) => {
              if (text.trim()) send(text.trim())
            }}
          >
            <PromptInputBody>
              <MessageInput pending={pending.length > 0} />
            </PromptInputBody>
            <PromptInputFooter>
              <PromptInputTools>
                {tools && tools.length > 0 && <ToolsMenu tools={tools} enabled={enabled} onChange={setEnabled} />}
                <span className="truncate px-2 text-xs text-muted-foreground">
                  {mode ? `Mode: ${mode.label} · every tool call asks first` : 'Every tool call asks first'}
                </span>
              </PromptInputTools>
              <PromptInputSubmit
                status={status}
                // Closing the response leaves the agent working; Stop also stops its run.
                onStop={() => {
                  stop()
                  stopRun({ data: { threadId } }).catch(() => {})
                }}
                disabled={!tools || pending.length > 0}
              />
            </PromptInputFooter>
          </PromptInput>
        </PromptInputProvider>
      </div>
    </div>
  )
}
