import assert from 'node:assert/strict'
import { test } from 'node:test'
import { awaitingApproval } from './audit.ts'
import type { AuditEntry } from './policy.ts'

const entry = (thread_id: string, call_id: string, event: AuditEntry['event']): AuditEntry => ({
  at: '2026-12-10T10:00:00+00:00', thread_id, call_id, event, action: 'restart_container', target: 'lab-web', args: {}, mode: 'recommend', detail: '',
})

test('awaitingApproval keeps asked calls with no decision, and never a change of mode', () => {
  const entries = [
    entry('t1', 'c1', 'asked'),
    entry('t1', 'c2', 'asked'),
    entry('t1', 'c2', 'approved'),
    entry('t2', 'c1', 'refused'),
    entry('t2', 'c1', 'asked'),
    entry('t3', 'c1', 'asked'),
    entry('web', 'm1', 'mode'),
  ]
  assert.deepEqual(awaitingApproval(entries).map((e) => `${e.thread_id}/${e.call_id}`), ['t1/c1', 't3/c1'])
})
