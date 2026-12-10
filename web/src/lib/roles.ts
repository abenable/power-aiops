import { createAccessControl } from 'better-auth/plugins/access'
import type { Mode } from './policy'

// `user` and `session` name what the Better Auth admin plugin checks on its routes; `policy` is ours.
export const ac = createAccessControl({
  user: ['create', 'list', 'set-role', 'set-password', 'delete'],
  session: ['revoke'],
  // `stop` lowers the mode to observe (the kill switch); `set-mode` sets any mode; `halt` stops every run.
  policy: ['set-mode', 'stop', 'halt'],
} as const)

// An operator sees every page, chats, approves or rejects held actions, and may stop every action.
export const roles = {
  operator: ac.newRole({ policy: ['stop'] }),
  admin: ac.newRole({
    user: ['create', 'list', 'set-role', 'set-password', 'delete'],
    session: ['revoke'],
    policy: ['set-mode', 'stop', 'halt'],
  }),
}

export type Role = keyof typeof roles
export const ROLES = ['operator', 'admin'] as const

export function can(role: string | null | undefined, permissions: Parameters<(typeof roles)['admin']['authorize']>[0]) {
  return !!role && Object.hasOwn(roles, role) && roles[role as Role].authorize(permissions).success
}

// Observe is the kill switch, open to operators too; any other mode needs an admin.
export function modePermission(mode: Mode) {
  return { policy: [mode === 'observe' ? 'stop' : 'set-mode'] } as const
}
