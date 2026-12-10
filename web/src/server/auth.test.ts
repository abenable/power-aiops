import assert from 'node:assert/strict'
import { test } from 'node:test'

process.env.AUTH_DB = ':memory:'
const { AuthError, auth, ready, requireUser } = await import('./auth.server.ts')
await ready

// The cookies a browser would send after `email` signs in.
async function signIn(email: string, role: 'admin' | 'operator') {
  await auth.api.createUser({ body: { email, name: email, password: 'password1', role } })
  const { headers } = await auth.api.signInEmail({ body: { email, password: 'password1' }, returnHeaders: true })
  return new Headers({ cookie: headers.getSetCookie().map((c) => c.split(';')[0]).join('; ') })
}

const call = (path: string, cookies: Headers, body: object) =>
  auth.handler(
    new Request(`http://localhost:3000/api/auth${path}`, {
      method: 'POST',
      headers: { cookie: cookies.get('cookie')!, 'content-type': 'application/json', origin: 'http://localhost:3000' },
      body: JSON.stringify(body),
    }),
  )

const admin = await signIn('admin@example.com', 'admin')
const operator = await signIn('op@example.com', 'operator')
const { user: adminUser } = (await auth.api.getSession({ headers: admin }))!
const { user: opUser } = (await auth.api.getSession({ headers: operator }))!

test('only an admin may change the mode', async () => {
  assert.equal((await requireUser(admin, { policy: ['set-mode'] })).email, 'admin@example.com')
  assert.equal((await requireUser(operator)).email, 'op@example.com')
  await assert.rejects(requireUser(operator, { policy: ['set-mode'] }), (e) => e instanceof AuthError && e.status === 403)
  await assert.rejects(requireUser(new Headers()), (e) => e instanceof AuthError && e.status === 401)
})

test('an operator gets 403 from every user-management route', async () => {
  const routes: Array<[string, object]> = [
    ['/admin/create-user', { email: 'x@example.com', name: 'x', password: 'password1', role: 'operator' }],
    ['/admin/set-role', { userId: adminUser.id, role: 'operator' }],
    ['/admin/set-user-password', { userId: adminUser.id, newPassword: 'password2' }],
    ['/admin/remove-user', { userId: adminUser.id }],
    ['/admin/list-users', {}],
  ]
  for (const [path, body] of routes) {
    const response = path.endsWith('list-users')
      ? await auth.handler(new Request('http://localhost:3000/api/auth/admin/list-users', { headers: { cookie: operator.get('cookie')! } }))
      : await call(path, operator, body)
    assert.equal(response.status, 403, path)
  }
  assert.equal((await call('/admin/set-role', admin, { userId: opUser.id, role: 'operator' })).status, 200)
})

test('the last admin cannot be demoted or remove themselves', async () => {
  assert.equal((await call('/admin/set-role', admin, { userId: adminUser.id, role: 'operator' })).status, 400)
  assert.equal((await call('/admin/remove-user', admin, { userId: adminUser.id })).status, 400)
  // With a second admin, the first may step down.
  assert.equal((await call('/admin/set-role', admin, { userId: opUser.id, role: 'admin' })).status, 200)
  assert.equal((await call('/admin/set-role', admin, { userId: adminUser.id, role: 'operator' })).status, 200)
})

test('nobody can sign up from the browser', async () => {
  const response = await call('/sign-up/email', new Headers({ cookie: '' }), { email: 'new@example.com', name: 'n', password: 'password1' })
  assert.equal(response.status, 400)
})
