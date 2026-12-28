import type { AuditEntry } from './policy.ts'

const SETTLED = new Set(['approved', 'rejected', 'refused', 'started', 'expired', 'superseded'])

// Calls held for the operator: an `asked` entry with no decision, refusal or run after it, that has not lapsed.
export function awaitingApproval(entries: Array<AuditEntry>) {
  const key = (e: AuditEntry) => `${e.thread_id}/${e.call_id}`
  const settled = new Set(entries.filter((e) => SETTLED.has(e.event)).map(key))
  return entries.filter((e) => e.event === 'asked' && !settled.has(key(e)))
}
