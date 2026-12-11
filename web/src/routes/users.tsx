import { createFileRoute, getRouteApi, useRouter } from '@tanstack/react-router'
import { KeyRoundIcon, Trash2Icon, UserPlusIcon } from 'lucide-react'
import { useState } from 'react'
import type { ReactNode } from 'react'
import { Logo } from '@/components/logo'
import { PageHeader } from '@/components/page-header'
import { ErrorState, ForbiddenState } from '@/components/states'
import { PASSWORD_HINT } from '@/lib/password'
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
  AlertDialogTrigger,
} from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from '@/components/ui/dialog'
import { Field, FieldDescription, FieldError, FieldGroup, FieldLabel } from '@/components/ui/field'
import { Input } from '@/components/ui/input'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Spinner } from '@/components/ui/spinner'
import { Table, TableBody, TableCaption, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { formatDate } from '@/lib/format'
import { ROLES } from '@/lib/roles'
import type { Role } from '@/lib/roles'
import type { User } from '@/server/functions'
import { createUser, listUsers, removeUser, setUserPassword, setUserRole } from '@/server/functions'

// Admins only: the server functions refuse anyone else; operators see a clear forbidden page.
export const Route = createFileRoute('/users')({
  loader: () => listUsers(),
  head: () => ({ meta: [{ title: 'Users · Power-Aware AIOps Agent' }] }),
  component: Users,
  errorComponent: (props) => {
    const message = props.error instanceof Error ? props.error.message : String(props.error)
    return /only an admin/i.test(message) ? <ForbiddenState message={message} /> : <ErrorState {...props} />
  },
})

const root = getRouteApi('__root__')

const ROLE_INFO: Record<Role, string> = {
  operator: 'Sees every page, chats with the agent, approves or rejects held actions, and can stop every action.',
  admin: 'What an operator can do, and also changes the autonomy mode and manages users.',
}

// Adds a user, or with `user` sets that user's password.
function UserForm({ user, onDone }: { user?: User; onDone: () => void }) {
  const [role, setRole] = useState<Role>('operator')
  const [error, setError] = useState<string | null>(null)
  const [pending, setPending] = useState(false)
  const submit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    const password = String(form.get('password'))
    setPending(true)
    setError(null)
    try {
      if (user) await setUserPassword({ data: { userId: user.id, newPassword: password } })
      else await createUser({ data: { name: String(form.get('name')), email: String(form.get('email')), password, role } })
      onDone()
    } catch (e) {
      setError((e as Error).message)
      setPending(false)
    }
  }
  return (
    <form onSubmit={submit}>
      <FieldGroup>
        {!user && (
          <>
            <Field>
              <FieldLabel htmlFor="name">Name</FieldLabel>
              <Input id="name" name="name" maxLength={100} required autoFocus />
            </Field>
            <Field>
              <FieldLabel htmlFor="email">Email</FieldLabel>
              <Input id="email" name="email" type="email" maxLength={200} autoComplete="off" required />
            </Field>
          </>
        )}
        <Field>
          <FieldLabel htmlFor="password">{user ? 'New password' : 'Password'}</FieldLabel>
          <Input id="password" name="password" type="password" autoComplete="new-password" minLength={10} maxLength={128} required />
          <FieldDescription>
            {PASSWORD_HINT} Give it to them yourself.{user && ' They are signed out everywhere.'}
          </FieldDescription>
        </Field>
        {!user && (
          <Field>
            <FieldLabel htmlFor="role">Role</FieldLabel>
            <Select value={role} onValueChange={(value) => setRole(value as Role)}>
              <SelectTrigger id="role" className="w-full">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {ROLES.map((r) => (
                  <SelectItem key={r} value={r}>
                    {r}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <FieldDescription>{ROLE_INFO[role]}</FieldDescription>
          </Field>
        )}
        <FieldError>{error}</FieldError>
        <DialogFooter>
          <DialogClose asChild>
            <Button type="button" variant="outline">
              Cancel
            </Button>
          </DialogClose>
          <Button type="submit" disabled={pending}>
            {pending && <Spinner data-icon="inline-start" />}
            {user ? 'Set password' : 'Add user'}
          </Button>
        </DialogFooter>
      </FieldGroup>
    </form>
  )
}

function UserDialog({ user, children }: { user?: User; children: ReactNode }) {
  const router = useRouter()
  const [open, setOpen] = useState(false)
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>{children}</DialogTrigger>
      <DialogContent className="sm:max-w-sm">
        <DialogHeader>
          <Logo className="mb-2" />
          <DialogTitle>{user ? `New password for ${user.name}` : 'Add a user'}</DialogTitle>
          <DialogDescription>{user ? user.email : 'They sign in with this email and password.'}</DialogDescription>
        </DialogHeader>
        <UserForm
          user={user}
          onDone={() => {
            setOpen(false)
            router.invalidate()
          }}
        />
      </DialogContent>
    </Dialog>
  )
}

function Users() {
  const users = Route.useLoaderData()
  const me = root.useLoaderData().user
  const router = useRouter()
  const [error, setError] = useState<string | null>(null)
  const run = async (change: () => Promise<unknown>) => {
    setError(null)
    try {
      await change()
    } catch (e) {
      setError((e as Error).message)
    }
    await router.invalidate()
  }
  return (
    <div className="flex min-h-dvh flex-col">
      <PageHeader crumbs={[{ label: 'Users' }]}>
        <UserDialog>
          <Button size="sm">
            <UserPlusIcon data-icon="inline-start" />
            Add user
          </Button>
        </UserDialog>
      </PageHeader>
      <div className="flex w-full flex-col gap-6 p-4 md:p-8">
        <div className="flex flex-col gap-2">
          <h1 className="text-4xl font-medium md:text-5xl">Users</h1>
          <p className="text-muted-foreground">
            Who can sign in. Operators see every page, chat with the agent, and approve or reject held actions. Admins can
            also change the autonomy mode and manage users here.
          </p>
        </div>
        {error && (
          <Alert variant="destructive">
            <AlertTitle>Nothing was changed</AlertTitle>
            <AlertDescription>{error}</AlertDescription>
          </Alert>
        )}
        <div className="overflow-hidden rounded-xl border bg-card">
          <Table>
            <TableCaption className="sr-only">People who can sign in, and their roles</TableCaption>
            <TableHeader>
              <TableRow>
                <TableHead scope="col">Name</TableHead>
                <TableHead scope="col">Email</TableHead>
                <TableHead scope="col">Role</TableHead>
                <TableHead scope="col">Added (UTC)</TableHead>
                <TableHead scope="col">
                  <span className="sr-only">Password and removal</span>
                </TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {users.map((u) => (
                <TableRow key={u.id}>
                  <TableCell className="font-medium">
                    {u.name}
                    {u.id === me?.id && <span className="text-muted-foreground"> (you)</span>}
                  </TableCell>
                  <TableCell>{u.email}</TableCell>
                  <TableCell>
                    <Select value={u.role} onValueChange={(role) => run(() => setUserRole({ data: { userId: u.id, role: role as Role } }))}>
                      <SelectTrigger size="sm" aria-label={`Role of ${u.name}`}>
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        {ROLES.map((r) => (
                          <SelectItem key={r} value={r}>
                            {r}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </TableCell>
                  <TableCell className="whitespace-nowrap text-muted-foreground tabular-nums">{formatDate(u.createdAt)}</TableCell>
                  <TableCell className="text-right whitespace-nowrap">
                    <UserDialog user={u}>
                      <Button variant="ghost" size="sm">
                        <KeyRoundIcon data-icon="inline-start" />
                        Password
                      </Button>
                    </UserDialog>
                    <AlertDialog>
                      <AlertDialogTrigger asChild>
                        <Button variant="ghost" size="sm" disabled={u.id === me?.id} title={u.id === me?.id ? "You can't remove yourself" : undefined}>
                          <Trash2Icon data-icon="inline-start" />
                          Remove
                        </Button>
                      </AlertDialogTrigger>
                      <AlertDialogContent>
                        <AlertDialogHeader>
                          <AlertDialogTitle>Remove {u.name}?</AlertDialogTitle>
                          <AlertDialogDescription>
                            {u.email} is signed out and can't sign in again. Their past approvals stay in the audit log.
                          </AlertDialogDescription>
                        </AlertDialogHeader>
                        <AlertDialogFooter>
                          <AlertDialogCancel>Cancel</AlertDialogCancel>
                          <AlertDialogAction variant="destructive" onClick={() => run(() => removeUser({ data: { userId: u.id } }))}>
                            Remove
                          </AlertDialogAction>
                        </AlertDialogFooter>
                      </AlertDialogContent>
                    </AlertDialog>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      </div>
    </div>
  )
}
