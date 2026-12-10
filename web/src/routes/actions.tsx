import { createFileRoute, getRouteApi, useRouter } from '@tanstack/react-router'
import { RotateCwIcon, ShieldCheckIcon } from 'lucide-react'
import { useState } from 'react'
import { AuditTable } from '@/components/audit-table'
import { PageHeader } from '@/components/page-header'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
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
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Empty, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from '@/components/ui/empty'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group'
import { MODES, MODE_INFO } from '@/lib/policy'
import type { Mode, Policy } from '@/lib/policy'
import { listAudit, setPolicyMode } from '@/server/functions'

export const Route = createFileRoute('/actions')({
  loader: () => listAudit({ data: {} }).catch(() => null),
  head: () => ({ meta: [{ title: 'Actions · Power-Aware AIOps Agent' }] }),
  component: Actions,
})

const root = getRouteApi('__root__')

// What a higher mode lets the agent do without asking, named action by action.
function unasked(mode: Mode, actions: Record<string, boolean>) {
  const names = (reversible: boolean) => Object.keys(actions).filter((a) => actions[a] === reversible).join(', ')
  if (mode === 'recommend') return 'Nothing runs until you approve it.'
  if (mode === 'confirm') return `Runs without asking: ${names(true)}. Asks first: ${names(false)}.`
  return `Runs without asking: ${names(true)}, and ${names(false)} where a rule names the action.`
}

function ModeControl({ policy }: { policy: Policy }) {
  const router = useRouter()
  // The server refuses anyone else too; this only says so up front.
  const admin = root.useLoaderData().user?.role === 'admin'
  const [raiseTo, setRaiseTo] = useState<Mode | null>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const apply = async (mode: Mode) => {
    setSaving(true)
    setError(null)
    try {
      await setPolicyMode({ data: { mode } })
      await router.invalidate()
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setSaving(false)
    }
  }
  // Raising asks first; lowering is always safe, so it applies at once.
  const pick = (value: string) => {
    const mode = value as Mode
    if (!value || mode === policy.mode) return
    if (MODES.indexOf(mode) > MODES.indexOf(policy.mode)) setRaiseTo(mode)
    else apply(mode)
  }
  return (
    <Card id="mode" className="scroll-mt-16">
      <CardHeader>
        <CardDescription>Autonomy mode</CardDescription>
        <CardTitle className="text-2xl">{MODE_INFO[policy.mode].label}</CardTitle>
        <CardDescription>
          Up to {policy.max_actions_per_incident} actions per incident (one conversation).{' '}
          {admin ? (
            <>
              Pick a mode to change it. It is saved to <code className="font-mono">policy.toml</code> and applies from
              the agent's next step, here and on Discord.
            </>
          ) : (
            'Only an admin can change the mode.'
          )}
        </CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-4">
        <ToggleGroup
          type="single"
          variant="outline"
          value={policy.mode}
          onValueChange={pick}
          disabled={saving || !admin}
          aria-label="Autonomy mode"
          className="grid w-full sm:grid-cols-2 lg:grid-cols-4"
        >
          {MODES.map((mode, i) => (
            <ToggleGroupItem
              key={mode}
              value={mode}
              className="h-full flex-col items-start justify-start gap-1 p-3 text-left whitespace-normal data-[state=on]:border-primary data-[state=on]:bg-primary/10"
            >
              <span className="flex items-center gap-2">
                <span className="flex size-5 items-center justify-center rounded-full border text-xs tabular-nums">{i + 1}</span>
                {MODE_INFO[mode].label}
              </span>
              <span className="text-xs font-normal text-muted-foreground">{MODE_INFO[mode].description}</span>
            </ToggleGroupItem>
          ))}
        </ToggleGroup>
        {error && (
          <Alert variant="destructive">
            <AlertTitle>The mode was not changed</AlertTitle>
            <AlertDescription>{error}</AlertDescription>
          </Alert>
        )}
      </CardContent>
      <AlertDialog open={raiseTo !== null} onOpenChange={(open) => !open && setRaiseTo(null)}>
        {raiseTo && (
          <AlertDialogContent>
            <AlertDialogHeader>
              <AlertDialogTitle>Raise the mode to {MODE_INFO[raiseTo].label}?</AlertDialogTitle>
              <AlertDialogDescription>
                {MODE_INFO[raiseTo].description} {unasked(raiseTo, policy.actions)} The rules below still apply, and you can
                lower the mode at any time.
              </AlertDialogDescription>
            </AlertDialogHeader>
            <AlertDialogFooter>
              <AlertDialogCancel>Cancel</AlertDialogCancel>
              <AlertDialogAction onClick={() => apply(raiseTo)}>Raise the mode</AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        )}
      </AlertDialog>
    </Card>
  )
}

function PolicyCards({ policy }: { policy: Policy }) {
  const actions = Object.entries(policy.actions)
  return (
    <>
      <ModeControl policy={policy} />
      <div className="grid gap-6 md:grid-cols-[2fr_1fr]">
        <Card>
          <CardHeader>
            <CardTitle>Rules</CardTitle>
            <CardDescription>
              Checked in order; the first match wins. Anything no rule covers gets the mode above, and no rule goes above it.
            </CardDescription>
          </CardHeader>
          <CardContent>
            {policy.rules.length ? (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead scope="col">Action</TableHead>
                    <TableHead scope="col">Target</TableHead>
                    <TableHead scope="col">Mode</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {policy.rules.map((rule, i) => (
                    <TableRow key={i}>
                      <TableCell className="font-mono">{rule.action}</TableCell>
                      <TableCell className="font-mono">{rule.target}</TableCell>
                      <TableCell>{MODE_INFO[rule.mode].label}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            ) : (
              <p className="text-sm text-muted-foreground">No rules. The mode above applies to every action.</p>
            )}
          </CardContent>
        </Card>
        <Card className="self-start">
          <CardHeader>
            <CardTitle>Actions it may take</CardTitle>
          </CardHeader>
          <CardContent>
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead scope="col">Action</TableHead>
                  <TableHead scope="col">Can be undone</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {actions.map(([name, reversible]) => (
                  <TableRow key={name}>
                    <TableCell className="font-mono">{name}</TableCell>
                    <TableCell>{reversible ? 'Yes' : 'No'}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </CardContent>
        </Card>
      </div>
    </>
  )
}

function Actions() {
  const entries = Route.useLoaderData()
  const { policy } = root.useLoaderData()
  const router = useRouter()
  return (
    <div className="flex min-h-dvh flex-col">
      <PageHeader crumbs={[{ label: 'Actions' }]}>
        <Button variant="ghost" size="sm" onClick={() => router.invalidate()}>
          <RotateCwIcon data-icon="inline-start" />
          Refresh
        </Button>
      </PageHeader>
      <div className="mx-auto flex w-full max-w-5xl flex-col gap-6 p-4 md:p-8">
        <div className="flex flex-col gap-2">
          <h1 className="text-4xl font-medium md:text-5xl">Actions</h1>
          <p className="text-muted-foreground">
            Every action the agent asked for, took or was refused, newest first, and the operating policy that decided it.
          </p>
        </div>
        {entries === null ? (
          <Alert variant="destructive">
            <AlertTitle>Couldn't load the audit log</AlertTitle>
            <AlertDescription>The agent API didn't answer, or is too old to serve it.</AlertDescription>
          </Alert>
        ) : entries.length === 0 ? (
          <Empty className="border">
            <EmptyHeader>
              <EmptyMedia variant="icon">
                <ShieldCheckIcon />
              </EmptyMedia>
              <EmptyTitle>No actions yet</EmptyTitle>
              <EmptyDescription>
                {policy?.mode === 'observe' ? 'In observe mode the agent takes none.' : 'They appear here as the agent asks for or takes them.'}
              </EmptyDescription>
            </EmptyHeader>
          </Empty>
        ) : (
          <div className="overflow-hidden rounded-xl border bg-card">
            <AuditTable entries={entries} />
          </div>
        )}
        <h2 className="pt-4 text-2xl font-medium">Policy</h2>
        {policy ? (
          <PolicyCards policy={policy} />
        ) : (
          <Alert variant="destructive">
            <AlertTitle>Couldn't load the operating policy</AlertTitle>
            <AlertDescription>The agent API didn't answer, or is too old to serve it.</AlertDescription>
          </Alert>
        )}
      </div>
    </div>
  )
}
