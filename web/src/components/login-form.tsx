import { cn } from 'cn'
import { useState } from 'react'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Field, FieldError, FieldGroup, FieldLabel } from '@/components/ui/field'
import { Input } from '@/components/ui/input'
import { Spinner } from '@/components/ui/spinner'
import { sameOriginPath } from '@/lib/utils'

function insecureHttp() {
  if (typeof window === 'undefined') return false
  if (window.location.protocol === 'https:') return false
  const host = window.location.hostname
  return host !== '127.0.0.1' && host !== 'localhost' && host !== '[::1]'
}

// shadcn's login-03 block, cut to email and password: there is no sign-up, reset link or social login.
export function LoginForm({ redirect, className, ...props }: React.ComponentProps<'div'> & { redirect?: string }) {
  const [error, setError] = useState<string | null>(null)
  const [pending, setPending] = useState(false)
  const signIn = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    setPending(true)
    setError(null)
    const response = await fetch('/api/auth/sign-in/email', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email: form.get('email'), password: form.get('password') }),
    }).catch(() => null)
    // A full load, so every loader runs again as the signed-in user.
    if (response?.ok) return window.location.assign(sameOriginPath(redirect, window.location.origin))
    const body = await response?.json().catch(() => null)
    setError(body?.message ?? 'The web server did not answer. Try again.')
    setPending(false)
  }
  return (
    <div className={cn('flex flex-col gap-6', className)} {...props}>
      <Card>
        <CardHeader className="text-center">
          <CardTitle className="text-xl">Sign in</CardTitle>
          <CardDescription>Power-Aware AIOps Agent. An admin gives you your email and password.</CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={signIn}>
            <FieldGroup>
              {insecureHttp() && (
                <Alert variant="destructive">
                  <AlertTitle>Unencrypted connection</AlertTitle>
                  <AlertDescription>
                    This page is plain HTTP. Your password and session cookie can be read on the network. Prefer the
                    Tailscale address, or put HTTPS in front and set BETTER_AUTH_URL to https://…
                  </AlertDescription>
                </Alert>
              )}
              <Field>
                <FieldLabel htmlFor="email">Email</FieldLabel>
                <Input id="email" name="email" type="email" autoComplete="username" required autoFocus />
              </Field>
              <Field>
                <FieldLabel htmlFor="password">Password</FieldLabel>
                <Input id="password" name="password" type="password" autoComplete="current-password" required />
              </Field>
              <Field>
                <Button type="submit" disabled={pending}>
                  {pending && <Spinner data-icon="inline-start" />}
                  Sign in
                </Button>
                <FieldError>{error}</FieldError>
              </Field>
            </FieldGroup>
          </form>
        </CardContent>
      </Card>
    </div>
  )
}
