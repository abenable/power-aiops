import assert from 'node:assert/strict'
import { test } from 'node:test'

import { can, modePermission } from '../lib/roles.ts'
import { MODES } from '../lib/policy.ts'
import { sameOriginPath } from '../lib/utils.ts'

process.env.AUTH_DB = ':memory:'
const { auth, gate, ready } = await import('./auth.server.ts')
await ready

// The cookies a browser would send after `email` signs in.
async function signIn(email: string, role: 'admin' | 'operator') {
  await auth.api.createUser({ body: { email, name: email, password: 'password12', role } })
  const { headers } = await auth.api.signInEmail({ body: { email, password: 'password12' }, returnHeaders: true })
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

test('signed out, a page goes to sign-in and anything else gets 401', async () => {
  const at = (path: string, init: RequestInit = {}) => gate(new Request(`http://localhost:3000${path}`, init))
  assert.equal((await at('/'))?.headers.get('location'), '/login')
  assert.equal((await at('/actions?x=1'))?.headers.get('location'), '/login?redirect=%2Factions%3Fx%3D1')
  assert.equal((await at('/api/chat', { method: 'POST' }))?.status, 401)
  // A server function: 401, with a redirect Start's client follows to the sign-in page.
  const fn = await at('/_serverFn/abc', { headers: { 'x-tsr-serverFn': 'true' } })
  assert.equal(fn?.status, 401)
  assert.deepEqual(await fn?.json(), { isSerializedRedirect: true, to: '/login', reloadDocument: true })
  assert.equal(await at('/login?redirect=%2Factions'), undefined)
  assert.equal(await at('/api/auth/get-session'), undefined)
  assert.equal(await at('/actions', { headers: admin }), undefined)
  assert.equal(await at('/api/chat', { method: 'POST', headers: operator }), undefined)
})

test('after sign-in, only a path on this site is followed', () => {
  const origin = 'http://192.168.88.10:3000'
  assert.equal(sameOriginPath('/actions?view=audit#x', origin), '/actions?view=audit#x')
  assert.equal(sameOriginPath(undefined, origin), '/')
  for (const evil of ['/\t/evil.com', '//evil.com', '/\\evil.com', '\\\\evil.com', 'https://evil.com/', 'javascript:alert(1)', 'http://[']) {
    assert.equal(sameOriginPath(evil, origin), '/', evil)
  }
})

test('only an admin may change the mode; anyone may stop', () => {
  assert.ok(can(adminUser.role, { policy: ['set-mode'] }))
  assert.ok(!can(opUser.role, { policy: ['set-mode'] }))
  assert.ok(!can('admin,operator', { policy: ['set-mode'] }))

  for (const mode of MODES) {
    assert.ok(can(adminUser.role, modePermission(mode)), mode)
    assert.equal(can(opUser.role, modePermission(mode)), mode === 'observe', mode)
  }
})

test('only an admin may halt the agent', () => {
  assert.ok(can(adminUser.role, { policy: ['halt'] }))
  assert.ok(!can(opUser.role, { policy: ['halt'] }))
})

test('an operator gets 403 from every user-management route', async () => {
  const routes: Array<[string, object]> = [
    ['/admin/create-user', { email: 'x@example.com', name: 'x', password: 'password12', role: 'operator' }],
    ['/admin/set-role', { userId: adminUser.id, role: 'operator' }],
    ['/admin/set-user-password', { userId: adminUser.id, newPassword: 'password23' }],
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

test('a role is exactly admin or operator, so the only admin stays one', async () => {
  const only = await signIn('only@example.com', 'admin')
  const { user } = (await auth.api.getSession({ headers: only }))!
  // Earlier tests left one other admin; demote it so `only` is the last.
  const others = await auth.api.listUsers({ headers: only, query: { filterField: 'role', filterValue: 'admin' } })
  for (const other of others.users.filter((u) => u.id !== user.id)) {
    assert.equal((await call('/admin/set-role', only, { userId: other.id, role: 'operator' })).status, 200)
  }
  for (const role of [['admin', 'operator'], 'admin,operator', 'operator,admin', 'owner', '']) {
    assert.equal((await call('/admin/set-role', only, { userId: user.id, role })).status, 400, JSON.stringify(role))
  }
  assert.equal((await call('/admin/create-user', only, { email: 'z@example.com', name: 'z', password: 'password12', role: ['admin', 'operator'] })).status, 400)
  assert.equal((await auth.api.getSession({ headers: only }))!.user.role, 'admin')
})

test('nobody can sign up from the browser', async () => {
  const response = await call('/sign-up/email', new Headers({ cookie: '' }), { email: 'new@example.com', name: 'n', password: 'password12' })
  assert.equal(response.status, 400)
})
