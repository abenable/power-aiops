import { Link, createFileRoute, useRouter } from '@tanstack/react-router'
import { CalendarClockIcon, RotateCwIcon } from 'lucide-react'
import { PageHeader } from '@/components/page-header'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Empty, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from '@/components/ui/empty'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { formatDate } from '@/lib/format'
import { SCHEDULE_KIND, repeats, standing } from '@/lib/schedules'
import { listSchedules } from '@/server/functions'

export const Route = createFileRoute('/upcoming')({
  loader: () => listSchedules(),
  head: () => ({ meta: [{ title: 'Upcoming · Power-Aware AIOps Agent' }] }),
  component: Upcoming,
})

function Upcoming() {
  const { schedules, waiting } = Route.useLoaderData()
  const router = useRouter()
  return (
    <div className="flex min-h-dvh flex-col">
      <PageHeader crumbs={[{ label: 'Upcoming' }]}>
        <Button variant="ghost" size="sm" onClick={() => router.invalidate({ filter: (m) => m.routeId === Route.id })}>
          <RotateCwIcon data-icon="inline-start" />
          Refresh
        </Button>
      </PageHeader>
      <div className="flex w-full flex-col gap-6 p-4 md:p-8">
        <div className="flex flex-col gap-2">
          <h1 className="text-4xl font-medium md:text-5xl">Upcoming</h1>
          <p className="text-muted-foreground">
            What the agent will do next without being asked. To change or drop a goal or a follow-up, tell the agent on its conversation.
          </p>
        </div>
        <Card>
          <CardHeader>
            <CardTitle>Inbox</CardTitle>
            <CardDescription>Alerts and due checks that no run has finished with yet. They survive a restart and wait out a halt.</CardDescription>
          </CardHeader>
          <CardContent>
            {waiting.length ? (
              <Table>
                <caption className="sr-only">Events waiting for a run of the agent</caption>
                <TableHeader>
                  <TableRow>
                    <TableHead scope="col">Since (UTC)</TableHead>
                    <TableHead scope="col">About</TableHead>
                    <TableHead scope="col">Standing</TableHead>
                    <TableHead scope="col">Message</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {waiting.map((e) => (
                    <TableRow key={e.id}>
                      <TableCell className="whitespace-nowrap text-muted-foreground tabular-nums">{formatDate(e.at)}</TableCell>
                      <TableCell className="font-mono">{e.target || e.thread_id}</TableCell>
                      <TableCell>
                        <Badge variant={e.attempts ? 'destructive' : e.status === 'running' ? 'secondary' : 'outline'}>{standing(e)}</Badge>
                      </TableCell>
                      <TableCell className="max-w-md truncate text-muted-foreground">{e.message}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            ) : (
              <p className="text-sm text-muted-foreground">Nothing is waiting.</p>
            )}
          </CardContent>
        </Card>
        {schedules.length ? (
          <Card>
            <CardHeader>
              <CardTitle>Schedule</CardTitle>
              <CardDescription>Goals and follow-ups the agent set for itself, and the reports it writes.</CardDescription>
            </CardHeader>
            <CardContent>
              <Table>
                <caption className="sr-only">Scheduled runs, the next one first</caption>
                <TableHeader>
                  <TableRow>
                    <TableHead scope="col">Next (UTC)</TableHead>
                    <TableHead scope="col">What</TableHead>
                    <TableHead scope="col">How often</TableHead>
                    <TableHead scope="col">Conversation</TableHead>
                    <TableHead scope="col">Message</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {schedules.map((s) => (
                    <TableRow key={s.id}>
                      <TableCell className="whitespace-nowrap text-muted-foreground tabular-nums">{formatDate(s.next_at)}</TableCell>
                      <TableCell>{SCHEDULE_KIND[s.kind]}</TableCell>
                      <TableCell className="whitespace-nowrap">{repeats(s)}</TableCell>
                      <TableCell className="font-mono">
                        {/* The runtime's own schedules may not have run yet, so there may be no transcript to open. */}
                        {s.kind === 'goal' || s.kind === 'agent' ? (
                          <Link className="underline-offset-4 hover:underline" to="/transcripts/$threadId" params={{ threadId: s.thread_id }}>
                            {s.thread_id}
                          </Link>
                        ) : (
                          s.thread_id
                        )}
                      </TableCell>
                      <TableCell className="max-w-md min-w-64 whitespace-normal text-muted-foreground">{s.message || '–'}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </CardContent>
          </Card>
        ) : (
          <Empty className="border">
            <EmptyHeader>
              <EmptyMedia variant="icon">
                <CalendarClockIcon />
              </EmptyMedia>
              <EmptyTitle>Nothing scheduled</EmptyTitle>
              <EmptyDescription>Ask the agent to keep an eye on something, and its next check shows here.</EmptyDescription>
            </EmptyHeader>
          </Empty>
        )}
      </div>
    </div>
  )
}
