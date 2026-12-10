import { Link, createFileRoute, getRouteApi, useRouter } from '@tanstack/react-router'
import { OctagonPauseIcon, OctagonXIcon, PlayIcon } from 'lucide-react'
import { useState } from 'react'
import { PageHeader } from '@/components/page-header'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Card, CardAction, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Spinner } from '@/components/ui/spinner'
import { formatDate } from '@/lib/format'
import { MODE_INFO } from '@/lib/policy'
import { getHalt, getPolicy, setHalt, setPolicyMode } from '@/server/functions'

// Its own read of the policy, not the root's cached one, so the page shows the mode now.
export const Route = createFileRoute('/settings')({
  loader: async () => {
    const [policy, halt] = await Promise.all([getPolicy().catch(() => null), getHalt().catch(() => null)])
    return { policy, halt }
  },
  head: () => ({ meta: [{ title: 'Settings · Power-Aware AIOps Agent' }] }),
  component: Settings,
})

const root = getRouteApi('__root__')

// The kill switch: any signed-in user may lower the mode to observe; raising it again needs an admin.
// The button is never disabled on what the page last read: stopping twice is harmless.
function StopCard() {
  const { policy } = Route.useLoaderData()
  const { user } = root.useLoaderData()
  const router = useRouter()
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const stop = async () => {
    setSaving(true)
    setError(null)
    try {
      await setPolicyMode({ data: { mode: 'observe' } })
      await router.invalidate()
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setSaving(false)
    }
  }
  return (
    <Card className={policy?.mode === 'observe' ? undefined : 'border-destructive/50'}>
      <CardHeader>
        <CardTitle>Stop all actions</CardTitle>
        <CardDescription>
          Sets the mode to {MODE_INFO.observe.label} from the agent's next step, here and on Discord. It keeps watching,
          alerting and answering, but starts no action, and refuses held actions even if someone approves them later.
          After an outage the power fallback still undoes its own earlier steps. On Discord,{' '}
          <code className="font-mono">/stop</code> does the same.
        </CardDescription>
        <CardAction>
          <Button variant="destructive" onClick={stop} disabled={saving}>
            {saving ? <Spinner data-icon="inline-start" /> : <OctagonXIcon data-icon="inline-start" />}
            Stop all actions
          </Button>
        </CardAction>
      </CardHeader>
      <CardContent className="flex flex-col gap-4 text-sm text-muted-foreground">
        <p>
          {policy ? (
            <>
              Mode now: <span className="font-medium text-foreground">{MODE_INFO[policy.mode].label}</span>.{' '}
            </>
          ) : (
            "Couldn't load the mode from the agent API. "
          )}
          {user?.role === 'admin' ? 'To let it act again, raise the mode on the ' : 'An admin can raise the mode again on the '}
          <Link to="/actions" hash="mode" className="underline underline-offset-4">
            Actions page
          </Link>
          .
        </p>
        {error && (
          <Alert variant="destructive">
            <AlertTitle>Actions were not stopped</AlertTitle>
            <AlertDescription>
              {error} {OUTRIGHT}
            </AlertDescription>
          </Alert>
        )}
      </CardContent>
    </Card>
  )
}

// To stop the agent when the API itself does not answer.
const OUTRIGHT = (
  <>
    To stop the agent outright, run <code className="font-mono">sudo docker compose stop bot api</code> in{' '}
    <code className="font-mono">~/agent</code> on ctl.
  </>
)

// The halt stops the agent itself, not only its actions: every run, and every model call. Admins only.
function HaltCard() {
  const { halt } = Route.useLoaderData()
  const { user } = root.useLoaderData()
  const router = useRouter()
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const admin = user?.role === 'admin'
  const halted = halt?.halted ?? false
  const toggle = async () => {
    setSaving(true)
    setError(null)
    try {
      await setHalt({ data: { halted: !halted } })
      await router.invalidate()
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setSaving(false)
    }
  }
  return (
    <Card className={halted ? 'border-destructive/50' : undefined}>
      <CardHeader>
        <CardTitle>Halt the agent</CardTitle>
        <CardDescription>
          Stops every run now, here and on Discord, and refuses new ones. A run that slips through ends before its next
          model call, and a restart stays halted. Alerts still go out, and the power fallback still runs unless the mode
          is {MODE_INFO.observe.label}. The mode stays as it is, so to keep the agent from acting once the halt is
          lifted, stop all actions as well.
        </CardDescription>
        <CardAction>
          <Button variant={halted ? 'outline' : 'destructive'} onClick={toggle} disabled={saving || !admin}>
            {saving ? <Spinner data-icon="inline-start" /> : halted ? <PlayIcon data-icon="inline-start" /> : <OctagonPauseIcon data-icon="inline-start" />}
            {halted ? 'Lift the halt' : 'Halt the agent'}
          </Button>
        </CardAction>
      </CardHeader>
      <CardContent className="flex flex-col gap-4 text-sm text-muted-foreground">
        <p>
          {!halt ? "Couldn't load the halt from the agent API." : halted ? (
            <>
              <span className="font-medium text-foreground">Halted</span> since {formatDate(halt.at)} UTC
              {halt.by ? ` by ${halt.by}` : ''}. A run it stopped does not restart; the next message continues its thread.
            </>
          ) : (
            'Not halted.'
          )}
          {!admin && ' Only an admin can halt the agent or lift the halt.'}
        </p>
        {error && (
          <Alert variant="destructive">
            <AlertTitle>{halted ? 'The halt was not lifted' : 'The agent was not halted'}</AlertTitle>
            <AlertDescription>
              {error} {OUTRIGHT}
            </AlertDescription>
          </Alert>
        )}
      </CardContent>
    </Card>
  )
}

function Settings() {
  return (
    <div className="flex min-h-dvh flex-col">
      <PageHeader crumbs={[{ label: 'Settings' }]} />
      <div className="mx-auto flex w-full max-w-5xl flex-col gap-6 p-4 md:p-8">
        <h1 className="text-4xl font-medium md:text-5xl">Settings</h1>
        <StopCard />
        <HaltCard />
      </div>
    </div>
  )
}
