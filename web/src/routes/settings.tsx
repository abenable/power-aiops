import { Link, createFileRoute, getRouteApi, useRouter } from '@tanstack/react-router'
import { OctagonXIcon } from 'lucide-react'
import { useState } from 'react'
import { PageHeader } from '@/components/page-header'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Card, CardAction, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Spinner } from '@/components/ui/spinner'
import { MODE_INFO } from '@/lib/policy'
import { getPolicy, setPolicyMode } from '@/server/functions'

// Its own read of the policy, not the root's cached one, so the page shows the mode now.
export const Route = createFileRoute('/settings')({
  loader: () => getPolicy().catch(() => null),
  head: () => ({ meta: [{ title: 'Settings · Power-Aware AIOps Agent' }] }),
  component: Settings,
})

const root = getRouteApi('__root__')

// The kill switch: any signed-in user may lower the mode to observe; raising it again needs an admin.
// The button is never disabled on what the page last read: stopping twice is harmless.
function StopCard() {
  const policy = Route.useLoaderData()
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
              {error} To stop the agent outright, run <code className="font-mono">sudo docker compose stop bot api</code> in{' '}
              <code className="font-mono">~/agent</code> on ctl.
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
      </div>
    </div>
  )
}
