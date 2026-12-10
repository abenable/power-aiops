import { createAccessControl } from 'better-auth/plugins/access'

// `user` and `session` name what the Better Auth admin plugin checks on its routes; `policy` is ours.
export const ac = createAccessControl({
  user: ['create', 'list', 'set-role', 'set-password', 'delete'],
  session: ['revoke'],
  // `stop` lowers the mode to observe (the kill switch); `set-mode` sets any mode.
  policy: ['set-mode', 'stop'],
} as const)

// An operator sees every page, chats, approves or rejects held actions, and may stop every action.
export const roles = {
  operator: ac.newRole({ policy: ['stop'] }),
  admin: ac.newRole({
    user: ['create', 'list', 'set-role', 'set-password', 'delete'],
    session: ['revoke'],
    policy: ['set-mode', 'stop'],
  }),
}

export type Role = keyof typeof roles
export const ROLES = ['operator', 'admin'] as const

export function can(role: string | null | undefined, permissions: Parameters<(typeof roles)['admin']['authorize']>[0]) {
  return !!role && Object.hasOwn(roles, role) && roles[role as Role].authorize(permissions).success
}
