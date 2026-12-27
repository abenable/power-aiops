// The operating policy and its audit log, as the agent API serves them (GET /policy, GET /audit).

export const MODES = ['observe', 'recommend', 'confirm', 'self-heal'] as const
export type Mode = (typeof MODES)[number]

// The proposal's names for the autonomy modes (Section 3.6), and what each lets the agent do.
export const MODE_INFO: Record<Mode, { label: string; description: string }> = {
  observe: { label: 'Observe only', description: 'It reports and recommends, and takes no action.' },
  recommend: { label: 'Recommend', description: 'It proposes each action and waits for your approval.' },
  confirm: {
    label: 'Act with confirmation',
    description: 'It runs reversible actions on its own and asks before anything that cannot be undone.',
  },
  'self-heal': {
    label: 'Self-heal',
    description: 'It acts within the limits the policy sets, then reports what it did and why.',
  },
}

export type PolicyRule = { action: string; target: string; mode: Mode }

export type Policy = {
  mode: Mode
  max_actions_per_incident: number
  rules: Array<PolicyRule>
  // Every action the agent may take, and whether it can be undone.
  actions: Record<string, boolean>
}

// `mode` is the operator changing the mode (action set_mode, target policy), and `halt` and `unhalt` an admin
// halting the agent or lifting the halt (target agent): operator controls, not agent actions. `memory` is the
// agent changing one of its memory files (action write_memory, target memory/<file>). `ended` is a run the halt
// or the hourly model-call cap ended before its next model call (action halt or spend).
// `agreed` and `split` are the three diagnoses before an action the agent chose itself. `verified` and `no_effect`
// are the check after an action, and `undone` and `undo_failed` what became of one that did not help.
export type AuditEvent = 'asked' | 'approved' | 'rejected' | 'refused' | 'started' | 'done' | 'failed' | 'mode' | 'halt' | 'unhalt' | 'memory' | 'ended' | 'agreed' | 'split' | 'verified' | 'no_effect' | 'undone' | 'undo_failed'
export const CONTROL_EVENTS = new Set<AuditEvent>(['mode', 'halt', 'unhalt'])

export type AuditEntry = {
  at: string
  thread_id: string
  call_id: string
  event: AuditEvent
  action: string
  target: string
  args: Record<string, string | number | boolean | null>
  mode: Mode | ''
  detail: string
}

// GET /halt: whether every run is stopped, since when and by whom.
export type Halt = { halted: boolean; at?: string; by?: string }

// One recorded up/down transition (GET /events).
export type AgentEvent = { target: string; kind: string; state: string; at: string }
