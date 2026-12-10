import { Await, Link, createFileRoute, getRouteApi, useRouter } from '@tanstack/react-router'
import { MessageSquarePlusIcon, RotateCwIcon } from 'lucide-react'
import { AuditTable } from '@/components/audit-table'
import { PageHeader } from '@/components/page-header'
import { PowerCard } from '@/components/power-card'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardAction, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Item, ItemActions, ItemContent, ItemDescription, ItemGroup, ItemTitle } from '@/components/ui/item'
import { Skeleton } from '@/components/ui/skeleton'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { awaitingApproval } from '@/lib/audit'
import { formatDate } from '@/lib/format'
import { MODE_INFO } from '@/lib/policy'
import type { ClusterStatus } from '@/server/functions'
import { getPower, getStatus, listAudit, listEvents } from '@/server/functions'

export const Route = createFileRoute('/')({
  // The audit log and events are local reads; /status probes every endpoint and node and
  // /power asks the power service, so both stream in.
  loader: async () => {
    const [audit, events] = await Promise.all([
      listAudit({ data: { limit: 200 } }).catch(() => null),
      listEvents({ data: { hours: 24 } }).catch(() => null),
    ])
    const status = getStatus().catch(() => null)
    const power = Promise.all([status, getPower().catch(() => null)])
    return { audit, events, power, status }
  },
  head: () => ({ meta: [{ title: 'Overview · Power-Aware AIOps Agent' }] }),
  component: Overview,
})

const root = getRouteApi('__root__')

function Unavailable({ what }: { what: string }) {
  return <p className="text-sm text-muted-foreground">Couldn't load {what}.</p>
}

function ModeCard() {
  const { policy } = root.useLoaderData()
  return (
    <Card>
      <CardHeader>
        <CardDescription>Autonomy mode</CardDescription>
        <CardTitle className="text-2xl">{policy ? MODE_INFO[policy.mode].label : 'Unknown'}</CardTitle>
        <CardAction>
          <Button asChild variant="ghost" size="sm">
            <Link to="/actions" hash="mode">
              Change
            </Link>
          </Button>
        </CardAction>
      </CardHeader>
      <CardContent className="flex flex-col gap-2 text-sm">
        {policy ? (
          <>
            <p>{MODE_INFO[policy.mode].description}</p>
            <p className="text-muted-foreground">
              Up to {policy.max_actions_per_incident} actions per incident. Set in{' '}
              <code className="font-mono">policy.toml</code>.
            </p>
          </>
        ) : (
          <Unavailable what="the operating policy" />
        )}
      </CardContent>
    </Card>
  )
}

function HealthRow({ label, total, down, ok }: { label: string; total: number; down: Array<string>; ok: string }) {
  return (
    <Item role="listitem" variant="outline" size="sm">
      <ItemContent>
        <ItemTitle>{label}</ItemTitle>
        {down.length > 0 && <ItemDescription className="font-mono text-destructive">Down: {down.join(', ')}</ItemDescription>}
      </ItemContent>
      <ItemActions className="text-muted-foreground tabular-nums">
        {total ? `${total - down.length} of ${total} ${ok}` : 'None configured'}
      </ItemActions>
    </Item>
  )
}

function HealthCard({ status }: { status: Promise<ClusterStatus | null> }) {
  return (
    <Card>
      <CardHeader>
        <CardDescription>Cluster health</CardDescription>
        <CardAction>
          <Button asChild variant="ghost" size="sm">
            <Link to="/nodes">Nodes</Link>
          </Button>
        </CardAction>
      </CardHeader>
      <CardContent>
        <Await promise={status} fallback={<Skeleton className="h-36 w-full" />}>
          {(s) =>
            s ? (
              <ItemGroup>
                <HealthRow label="Nodes" total={s.nodes.length} down={s.nodes_down} ok="up" />
                <HealthRow label="Containers" total={s.containers.length} down={s.containers_down} ok="running" />
                <HealthRow label="Endpoints" total={s.endpoints.length} down={s.endpoints_down} ok="reachable" />
              </ItemGroup>
            ) : (
              <Unavailable what="the cluster status" />
            )
          }
        </Await>
      </CardContent>
    </Card>
  )
}

function Overview() {
  const { audit, events, power, status } = Route.useLoaderData()
  const router = useRouter()
  const waiting = audit && awaitingApproval(audit)
  return (
    <div className="flex min-h-dvh flex-col">
      <PageHeader crumbs={[{ label: 'Overview' }]}>
        <Button variant="ghost" size="sm" onClick={() => router.invalidate()}>
          <RotateCwIcon data-icon="inline-start" />
          Refresh
        </Button>
      </PageHeader>
      <div className="mx-auto flex w-full max-w-5xl flex-col gap-6 p-4 md:p-8">
        <div className="flex flex-col gap-4 md:flex-row md:items-end md:justify-between">
          <div className="flex flex-col gap-2">
            <h1 className="text-4xl font-medium md:text-5xl">Overview</h1>
            <p className="text-muted-foreground">
              The agent watches the cluster on its own, acts only as the operating policy allows, and logs every action.
            </p>
          </div>
          <Button asChild className="self-start md:self-auto">
            <Link to="/chat">
              <MessageSquarePlusIcon data-icon="inline-start" />
              Ask the agent
            </Link>
          </Button>
        </div>

        <div className="grid gap-6 md:grid-cols-2">
          <ModeCard />
          <HealthCard status={status} />
        </div>

        <Card>
          <CardHeader>
            <CardTitle>Waiting for approval</CardTitle>
            <CardDescription>Actions the policy held until you approve or reject them in their conversation.</CardDescription>
          </CardHeader>
          <CardContent>
            {!waiting ? (
              <Unavailable what="the audit log" />
            ) : waiting.length === 0 ? (
              <p className="text-sm text-muted-foreground">Nothing is waiting.</p>
            ) : (
              <ItemGroup>
                {waiting.map((e) => (
                  <Item key={`${e.thread_id}/${e.call_id}`} role="listitem" variant="outline" size="sm">
                    <ItemContent>
                      <ItemTitle className="font-mono">
                        {e.action} <span className="text-muted-foreground">{e.target}</span>
                      </ItemTitle>
                      <ItemDescription className="tabular-nums">
                        {formatDate(e.at)} UTC{e.mode && ` · ${MODE_INFO[e.mode].label}`}
                      </ItemDescription>
                    </ItemContent>
                    <ItemActions>
                      <Button asChild variant="secondary" size="sm">
                        <Link to="/c/$threadId" params={{ threadId: e.thread_id }}>
                          Review
                        </Link>
                      </Button>
                    </ItemActions>
                  </Item>
                ))}
              </ItemGroup>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Recent actions</CardTitle>
            <CardDescription>What the agent asked for, took or was refused.</CardDescription>
            <CardAction>
              <Button asChild variant="ghost" size="sm">
                <Link to="/actions">View all</Link>
              </Button>
            </CardAction>
          </CardHeader>
          <CardContent>
            {!audit ? (
              <Unavailable what="the audit log" />
            ) : audit.length === 0 ? (
              <p className="text-sm text-muted-foreground">No actions yet.</p>
            ) : (
              <AuditTable entries={audit.slice(0, 8)} />
            )}
          </CardContent>
        </Card>

        <div className="grid gap-6 md:grid-cols-2">
          <Card>
            <CardHeader>
              <CardTitle>Recent events</CardTitle>
              <CardDescription>Up and down changes in the last 24 hours.</CardDescription>
            </CardHeader>
            <CardContent>
              {!events ? (
                <Unavailable what="events" />
              ) : events.length === 0 ? (
                <p className="text-sm text-muted-foreground">No changes in the last 24 hours.</p>
              ) : (
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead scope="col">Time (UTC)</TableHead>
                      <TableHead scope="col">Target</TableHead>
                      <TableHead scope="col">State</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {events.slice(-8).reverse().map((e, i) => (
                      <TableRow key={i}>
                        <TableCell className="whitespace-nowrap text-muted-foreground tabular-nums">{formatDate(e.at)}</TableCell>
                        <TableCell>
                          <span className="font-mono">{e.target}</span> <span className="text-muted-foreground">{e.kind}</span>
                        </TableCell>
                        <TableCell>
                          <Badge variant={e.state === 'down' ? 'destructive' : 'secondary'}>{e.state}</Badge>
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              )}
            </CardContent>
          </Card>
          <Await promise={power} fallback={<Skeleton className="h-48 w-full rounded-xl" />}>
            {([s, p]) => <PowerCard nodes={s?.nodes ?? []} power={p} />}
          </Await>
        </div>
      </div>
    </div>
  )
}
