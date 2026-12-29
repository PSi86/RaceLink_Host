import type { TaskSnapshot, TaskWait } from '@/api/types'

/** The step a running task is at, for the header and the dialogs. */
export interface TaskProgress {
  title: string
  text: string
  /** The step that runs, counted from 1, and how many there are. Null when the
   *  task has no steps or their number is not known. */
  step: number | null
  steps: number | null
  /** The task waits for more than the answer of the device it is at. */
  showWaits: boolean
}

const TITLES: Record<string, string> = {
  bulk_set_group: 'Move devices',
  channel_scan: 'Channel scan',
  clear_master_persist: 'Release devices',
  discover: 'Discover Devices',
  forget_master: 'Forget master MAC',
  force_groups: 'Re-sync group config',
  migrate_groups_to_network: 'Move groups to another network',
  onboarding_case_b: 'Pair Assistant',
  onboarding_case_c: 'Pair Assistant',
  rf_migration: 'Change radio settings',
  special_config: 'Save setting',
  status: 'Get Status',
  transfer_groups: 'Send group numbers',
}

export function taskTitle(name: string | null | undefined): string | undefined {
  return TITLES[name ?? '']
}

/** Steps that are not about one device. */
const STAGES: Record<string, string> = {
  INIT: 'starting',
  'pre-check': 'checking the devices',
  'gw-volatile-old': 'the gateway changes to the old settings',
  'discover-old': 'looking for devices with the old settings',
  'gateway-migration': 'the gateway gets the new settings',
  'gw-persist-new': 'the gateway gets the new settings',
  'gw-persist': 'the gateway gets the new settings',
  'gateway-restart': 'the gateway restarts',
  'wait-reboot': 'the gateway restarts',
  'device-restart': 'the devices restart',
  verification: 'looking for the devices with the new settings',
  restore: 'switching the gateway back',
}

const DEVICE_STAGES: Record<string, string> = {
  'device-migration': ' gets the new settings',
  push: ' gets the new settings',
  'metadata-only': ' is offline, it is only noted',
}

const sum = (waits: TaskWait[], key: 'answered' | 'expected') => waits.reduce((n, w) => n + (w[key] ?? 0), 0)

/** Null when no such task runs, or one that has a display of its own
 *  (firmware, presets). ``nameOf`` turns a MAC into the name of the device. */
export function taskProgress(task: TaskSnapshot, nameOf: (mac: string) => string): TaskProgress | null {
  const title = taskTitle(task.name)
  if (!title || task.state !== 'running') return null
  const meta = task.meta ?? {}
  const waits = task.waits ?? []
  const stage = String(meta.stage ?? '')
  const mac = meta.addr || meta.mac
  const steps = Number(meta.total) || null
  let step = steps === null || meta.index === undefined ? null : Number(meta.index)
  let text: string

  if (task.name === 'channel_scan') {
    // Counts from 0.
    if (step !== null && stage !== 'restore') step += 1
    text = STAGES[stage] ?? (meta.channel_id || meta.name ? [meta.channel_id, meta.name].filter(Boolean).join(' · ') : STAGES.INIT!)
  } else if (mac) {
    text = nameOf(String(mac)) + (DEVICE_STAGES[stage] ?? '')
    const retry = waits.find((w) => w.kind === 'reply' && w.round > 1)
    if (retry) text += `, no answer yet, attempt ${retry.round} of ${retry.rounds}`
  } else if (stage in STAGES) {
    text = STAGES[stage]!
    // ``found`` is what the rounds before this one have brought.
    if (meta.wanted) text += meta.found ? `, ${meta.found} of ${meta.wanted} found` : `, ${meta.wanted} expected`
  } else if (waits.length === 0) {
    text = STAGES.INIT!
  } else {
    const expected = sum(waits, 'expected')
    text = expected ? `${sum(waits, 'answered')} of ${expected} answered` : `${sum(waits, 'answered')} answered`
  }
  return { title, text, step, steps, showWaits: !mac && waits.length > 0 }
}

interface GroupResult {
  changed?: number
  timed_out?: number
  skipped_offline?: number
}

/** What a finished task has achieved. Undefined when it is not known how to say
 *  that in words. */
export function taskSummary(task: TaskSnapshot): string | undefined {
  const r = task.result as Record<string, unknown> | null | undefined
  if (!r) return undefined
  if (typeof r.summary === 'string') return r.summary
  const summary = (r.summary ?? {}) as Record<string, unknown>
  const count = (v: unknown) => (Array.isArray(v) ? v.length : Number(v) || 0)
  const list = (...parts: Array<[number, string] | string>) =>
    parts.map((p) => (typeof p === 'string' ? p : p[0] ? `${p[0]} ${p[1]}` : '')).filter(Boolean).join(', ')

  switch (task.name) {
    case 'channel_scan': {
      const n = Number(summary.channels)
      return `${summary.responders_total} answered on ${n} channel${n === 1 ? '' : 's'}`
    }
    case 'force_groups':
    case 'bulk_set_group':
    case 'transfer_groups': {
      const g = r as GroupResult
      return list(`${g.changed ?? 0} confirmed`, [g.timed_out ?? 0, 'did not answer'], [g.skipped_offline ?? 0, 'offline'])
    }
    case 'status':
      return list(`${r.updated ?? 0} answered`, [count(r.retried_success), 'of them when asked again'])
    case 'rf_migration':
    case 'migrate_groups_to_network':
    case 'onboarding_case_b': {
      if (r.error) return String(r.error)
      if (r.stage === 'missing') return `nothing changed, ${count(r.missing)} did not answer`
      const devices = (r.per_device ?? []) as Array<{ mac: string; status: string }>
      const having = (...states: string[]) => devices.filter((d) => states.includes(d.status)).map((d) => d.mac)
      const lost = new Set([...having('stranded', 'push_failed'), ...((r.stranded ?? []) as string[])])
      return list(
        `${having('verified', 'pushed').length} changed`,
        [lost.size, 'not found with the new settings'],
        [count(summary.skipped_offline) + count(summary.offline_skipped), 'offline'],
        [count(r.unknown), 'of other networks or new, left as they are'],
      )
    }
    case 'onboarding_case_c':
      if (r.error) return String(r.error)
      return list(`${summary.discovered ?? 0} found`, [count(r.stranded), 'did not answer'])
    case 'forget_master':
    case 'special_config':
      return 'confirmed'
    case 'clear_master_persist':
      return list(`${count(r.cleared)} released`, [count(r.skipped), 'did not answer'], [count(r.failed), 'failed'])
  }
  return undefined
}
