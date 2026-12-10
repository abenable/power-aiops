import { createFileRoute } from '@tanstack/react-router'
import { z } from 'zod'
import { LoginForm } from '@/components/login-form'
import { Logo } from '@/components/logo'

export const Route = createFileRoute('/login')({
  validateSearch: z.object({ redirect: z.string().max(2000).optional().catch(undefined) }),
  head: () => ({ meta: [{ title: 'Sign in · Power-Aware AIOps Agent' }] }),
  component: Login,
})

// Only a path on this site, so a crafted link can't send someone elsewhere after they sign in.
const local = (path?: string) => (path && /^\/(?![/\\])/.test(path) ? path : '/')

// The page layout of shadcn's login-03 block, with the Marconi Lab logo in its logo slot.
function Login() {
  const { redirect } = Route.useSearch()
  return (
    <div className="flex min-h-svh flex-col items-center justify-center gap-6 bg-muted p-6 md:p-10">
      <div className="flex w-full max-w-sm flex-col gap-6">
        <Logo className="self-center" />
        <LoginForm redirect={local(redirect)} />
      </div>
    </div>
  )
}
