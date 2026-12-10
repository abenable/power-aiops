// Accounts from the command line, for the first admin and for an admin who forgot their password.
// `npm run build` bundles it to .output/users.mjs, which the web container runs:
//   node .output/users.mjs add <email> <name> [--role admin|operator]
//   node .output/users.mjs password <email>
// The password is read from the terminal without echo, or from stdin when piped; never from the arguments.
import { execSync } from 'node:child_process'
import { createInterface } from 'node:readline/promises'
import { text } from 'node:stream/consumers'
import { parseArgs } from 'node:util'
import { ROLES } from '../src/lib/roles.ts'
import type { Role } from '../src/lib/roles.ts'
import { auth, ready } from '../src/server/auth.server.ts'

const USAGE = 'Usage: users.mjs add <email> <name> [--role admin|operator]\n       users.mjs password <email>'

async function readPassword(): Promise<string> {
  if (!process.stdin.isTTY) return (await text(process.stdin)).replace(/\r?\n$/, '')
  const lines = createInterface({ input: process.stdin, terminal: false })
  process.stdout.write('Password: ')
  execSync('stty -echo', { stdio: 'inherit' })
  try {
    return await lines.question('')
  } finally {
    execSync('stty echo', { stdio: 'inherit' })
    process.stdout.write('\n')
    lines.close()
  }
}

async function main() {
  const { positionals, values } = parseArgs({ allowPositionals: true, options: { role: { type: 'string', default: 'operator' } } })
  const [command, email, name] = positionals
  const role = values.role as Role
  if (!email || (command === 'add' ? !name || !ROLES.includes(role) : command !== 'password')) throw new Error(USAGE)
  await ready
  const ctx = await auth.$context
  const found = await ctx.internalAdapter.findUserByEmail(email)
  if (command === 'add' && found) throw new Error(`${email} already exists. To set a new password: users.mjs password ${email}`)
  if (command === 'password' && !found) throw new Error(`There is no user ${email}.`)
  const password = await readPassword()
  const { minPasswordLength, maxPasswordLength } = ctx.password.config
  if (password.length < minPasswordLength || password.length > maxPasswordLength) {
    throw new Error(`The password must be ${minPasswordLength} to ${maxPasswordLength} characters.`)
  }
  if (command === 'add') {
    // Called without a session, Better Auth's admin API lets the server create anyone.
    await auth.api.createUser({ body: { email, name, password, role } })
    console.log(`Added ${email} as ${role}.`)
  } else {
    await ctx.internalAdapter.updatePassword(found!.user.id, await ctx.password.hash(password))
    await ctx.internalAdapter.deleteUserSessions(found!.user.id)
    console.log(`Set a new password for ${email} and signed them out everywhere.`)
  }
}

main().then(
  () => process.exit(0),
  (error: Error) => {
    console.error(error.message)
    process.exit(1)
  },
)
