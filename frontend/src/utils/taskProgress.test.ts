import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it } from 'vitest'
import { nextTick } from 'vue'

import type { Device, TaskMeta, TaskSnapshot, TaskWait } from '@/api/types'
import MasterBar from '@/components/MasterBar.vue'
import TaskProgress from '@/components/TaskProgress.vue'
import { useDevicesStore } from '@/stores/devices'
import { useGatewayStore } from '@/stores/gateway'
import { taskProgress, taskSummary } from './taskProgress'

const wait = (w: Partial<TaskWait>): TaskWait => ({
  gateway_id: 'AA', kind: 'reply', round: 1, rounds: 3, answered: 0, expected: 1,
  window_s: 1.5, remaining_s: 1.5, done: false, ...w,
})
const task = (name: string, meta: TaskMeta = {}, waits: TaskWait[] = []): TaskSnapshot =>
  ({ id: 1, name, state: 'running', meta, waits }) as TaskSnapshot
const names: Record<string, string> = { M1: 'Gate 1', M2: 'Gate 2' }
const progress = (t: TaskSnapshot) => taskProgress(t, (mac) => names[mac] ?? mac)
const text = (...args: Parameters<typeof task>) => progress(task(...args))?.text

describe('taskProgress', () => {
  it('names the device of the step, and says when it does not answer', () => {
    const meta = { stage: 'RESYNC', index: 2, total: 5, addr: 'M2', message: 'raw' }
    expect(progress(task('force_groups', meta, [wait({})]))).toEqual({
      title: 'Re-sync group config', text: 'Gate 2', step: 2, steps: 5, showWaits: false,
    })
    expect(text('force_groups', meta, [wait({ round: 2 })])).toBe('Gate 2, no answer yet, attempt 2 of 3')
    expect(text('bulk_set_group', { stage: 'INIT', index: 0, total: 5, addr: null })).toBe('starting')
    expect(text('status', { index: 1, total: 2, addr: 'M9' })).toBe('M9')
  })

  it('goes through a channel change', () => {
    const at = (stage: string, more: TaskMeta = {}, waits: TaskWait[] = []) =>
      progress(task('rf_migration', { stage, index: 1, total: 8, ...more }, waits))
    expect(at('pre-check')?.text).toBe('checking the devices')
    expect(at('device-migration', { mac: 'M1' })?.text).toBe('Gate 1 gets the new settings')
    expect(at('gateway-migration')?.text).toBe('the gateway gets the new settings')
    expect(at('gateway-restart', {}, [wait({ kind: 'restart' })])).toMatchObject({
      text: 'the gateway restarts', showWaits: true,
    })
    expect(at('verification', { found: 4, wanted: 5 }, [wait({ kind: 'search' })])).toMatchObject({
      text: 'looking for the devices with the new settings, 4 of 5 found', showWaits: true,
    })
    // The host compares after each round, so nothing is known during the first.
    expect(at('verification', { found: 0, wanted: 5 })?.text)
      .toBe('looking for the devices with the new settings, 5 expected')
    expect(at('verification', { found: 0, wanted: 0 })?.text).toBe('looking for the devices with the new settings')
  })

  it('adds up the gateways of a status query', () => {
    const status = (answered: number, expected: number | null) => wait({ kind: 'status', answered, expected })
    expect(text('status', { groupId: null }, [status(2, 3), status(1, 2), status(0, null)])).toBe('3 of 5 answered')
    expect(text('discover', {}, [wait({ kind: 'search', answered: 2, expected: null })])).toBe('2 answered')
    expect(text('discover')).toBe('starting')
  })

  it('counts the channels of a scan from 1', () => {
    expect(progress(task('channel_scan', { stage: 'dwell', index: 0, total: 8, channel_id: 1, name: 'EU 1' })))
      .toMatchObject({ step: 1, steps: 8, text: '1 · EU 1' })
    expect(progress(task('channel_scan', { stage: 'restore', index: 8, total: 8 })))
      .toMatchObject({ step: 8, text: 'switching the gateway back' })
  })

  it('leaves tasks with a display of their own alone', () => {
    expect(progress(task('fwupdate', { stage: 'UPLOAD', index: 1, total: 2 }))).toBeNull()
    expect(progress({ ...task('status'), state: 'done' })).toBeNull()
  })
})

describe('taskSummary', () => {
  const summary = (name: string, result: Record<string, unknown>) =>
    taskSummary({ ...task(name), state: 'done', result })
  it('says what was achieved, and what was not', () => {
    expect(summary('force_groups', { changed: 5, timed_out: 0, skipped_offline: 0, total: 5 })).toBe('5 confirmed')
    expect(summary('transfer_groups', { changed: 2, timed_out: 1, skipped_offline: 3 }))
      .toBe('2 confirmed, 1 did not answer, 3 offline')
    expect(summary('status', { updated: 5, retried: 2, retried_success: 1 })).toBe('5 answered, 1 of them when asked again')
    expect(summary('status', { updated: 0 })).toBe('0 answered')
    expect(summary('discover', { summary: '3 devices answered' })).toBe('3 devices answered')
    expect(summary('channel_scan', { summary: { channels: 1, responders_total: 5 } })).toBe('5 answered on 1 channel')
    expect(summary('clear_master_persist', { cleared: ['a'], skipped: [{}], failed: [] })).toBe('1 released, 1 did not answer')
    expect(summary('special_config', { mac: 'M1', key: 'bri', value: 30 })).toBe('confirmed')
    expect(summary('forget_master', { mac: 'M1' })).toBe('confirmed')
    expect(summary('fwupdate', { x: 1 })).toBeUndefined()
  })
  it('counts every device of a channel change once', () => {
    const per_device = [
      { mac: 'A', status: 'verified' }, { mac: 'B', status: 'stranded' }, { mac: 'C', status: 'push_failed' },
    ]
    expect(summary('rf_migration', { per_device, stranded: ['B'], summary: { skipped_offline: ['D'] } }))
      .toBe('1 changed, 2 not found with the new settings, 1 offline')
    expect(summary('migrate_groups_to_network', {
      per_device: [{ mac: 'A', status: 'pushed' }, { mac: 'D', status: 'offline_metadata_only' }],
      stranded: [], summary: { offline_skipped: ['D'] },
    })).toBe('1 changed, 1 offline')
    expect(summary('onboarding_case_b', { per_device: [{ mac: 'A', status: 'pushed' }], stranded: ['Z'], summary: {} }))
      .toBe('1 changed, 1 not found with the new settings')
    expect(summary('rf_migration', { stage: 'missing', missing: ['A', 'B'], per_device: [], stranded: [], summary: {} }))
      .toBe('nothing changed, 2 did not answer')
    expect(summary('rf_migration', { error: 'gateway refused', per_device: [], stranded: [] })).toBe('gateway refused')
  })
})

describe('on the page', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    useDevicesStore().devices = [{ addr: 'M1', name: 'Gate 1' } as Device]
  })
  const width = (w: ReturnType<typeof mount>) => w.find('[data-bar]').attributes('style')

  it('the bar of the header fills with finished steps only', async () => {
    const gateway = useGatewayStore()
    const bar = mount(MasterBar)
    gateway.applyTask(task('force_groups', { index: 1, total: 4, addr: 'M1' }))
    await nextTick()
    expect(bar.text()).toContain('Re-sync group config: Gate 1')
    expect(bar.text()).toContain('1 / 4')
    expect(width(bar)).toBe('width: 0%;')
    gateway.applyTask(task('force_groups', { index: 4, total: 4, addr: 'M1' }))
    await nextTick()
    expect(width(bar)).toBe('width: 75%;')
    gateway.applyTask({ ...task('force_groups'), state: 'done', result: { changed: 4 }, started_ts: 1, ended_ts: 3 })
    await nextTick()
    expect(bar.find('[data-bar]').exists()).toBe(false)
    expect(bar.text()).toContain('Re-sync group config done · (2.0s) · 4 confirmed')
  })

  it('the header shows the wait of a task without steps', async () => {
    const bar = mount(MasterBar)
    useGatewayStore().applyTask(task('status', {}, [wait({ kind: 'status', answered: 1, expected: 3 })]))
    await nextTick()
    expect(bar.text()).toContain('Get Status: 1 of 3 answered')
    expect(bar.find('[data-bar]').classes()).toContain('running')
  })

  it('a dialog shows its task, its waits and the result, but no old result', async () => {
    const gateway = useGatewayStore()
    const done = { ...task('rf_migration'), state: 'done', result: { per_device: [{ mac: 'M1', status: 'verified' }] } }
    gateway.applyTask(done as TaskSnapshot)
    const dialog = mount(TaskProgress, { props: { names: ['rf_migration'] } })
    expect(dialog.text()).toBe('')
    gateway.applyTask(task('status', {}, [wait({})]))
    await nextTick()
    expect(dialog.text()).toBe('')
    const restart = wait({ kind: 'restart', rounds: 1, window_s: 4, remaining_s: 4 })
    gateway.applyTask({ ...task('rf_migration', { stage: 'gateway-restart', index: 3, total: 4 }, [restart]), id: 2 })
    await nextTick()
    expect(dialog.text()).toContain('the gateway restarts')
    expect(dialog.text()).toContain('Restarting, gets 4 s')
    gateway.applyTask({ ...done, id: 2 } as TaskSnapshot)
    await nextTick()
    expect(dialog.text()).toBe('Change radio settings: 1 changed')
  })
})
