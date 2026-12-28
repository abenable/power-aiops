import assert from 'node:assert/strict'
import { test } from 'node:test'
import { repeats, standing } from './schedules.ts'

test('repeats says how often in the largest whole unit', () => {
  const every = (every_minutes: number | null, kind: 'agent' | 'goal' | 'digest' = 'agent') => repeats({ kind, every_minutes })
  assert.deepEqual(
    [every(null), every(null, 'digest'), every(45), every(60), every(360), every(1440), every(10080), every(90)],
    ['Once', 'Repeats', 'Every 45 minutes', 'Every hour', 'Every 6 hours', 'Every day', 'Every 7 days', 'Every 90 minutes'],
  )
})

test('standing tells a held event from one that failed', () => {
  const next_at = '2026-12-10T10:05:00+00:00'
  assert.equal(standing({ status: 'running', attempts: 1, next_at }), 'Being handled now')
  assert.equal(standing({ status: 'waiting', attempts: 0, next_at: null }), 'Waiting for its turn')
  assert.equal(standing({ status: 'waiting', attempts: 0, next_at }), 'Held until 10:05 UTC')
  assert.equal(standing({ status: 'waiting', attempts: 1, next_at }), 'Failed 1 time, next try at 10:05 UTC')
  assert.equal(standing({ status: 'waiting', attempts: 2, next_at: null }), 'Failed 2 times')
})
