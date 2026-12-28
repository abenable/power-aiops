import type { InboxEvent, Schedule } from './policy.ts'

// What each kind of schedule is, in words.
export const SCHEDULE_KIND: Record<Schedule['kind'], string> = {
  goal: 'Goal check',
  agent: 'Follow-up',
  digest: 'Report',
  dream: 'Memory clean-up',
  status: 'Status snapshot',
}

// How often a schedule repeats. The runtime's own keep their hours in its settings, so the API gives no interval.
export function repeats(schedule: Pick<Schedule, 'kind' | 'every_minutes'>): string {
  const minutes = schedule.every_minutes
  if (!minutes) return schedule.kind === 'agent' ? 'Once' : 'Repeats'
  if (minutes % 1440 === 0) return minutes === 1440 ? 'Every day' : `Every ${minutes / 1440} days`
  if (minutes % 60 === 0) return minutes === 60 ? 'Every hour' : `Every ${minutes / 60} hours`
  return `Every ${minutes} minutes`
}

// Where an event in the inbox stands.
export function standing(event: Pick<InboxEvent, 'status' | 'attempts' | 'next_at'>): string {
  if (event.status === 'running') return 'Being handled now'
  const at = event.next_at?.slice(11, 16)
  if (event.attempts) return `Failed ${event.attempts} ${event.attempts === 1 ? 'time' : 'times'}${at ? `, next try at ${at} UTC` : ''}`
  return at ? `Held until ${at} UTC` : 'Waiting for its turn'
}
