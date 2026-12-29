// A channel change stops before anything happens when a device does not answer.
// The operator then decides, by name, what to do about it.

import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const post = vi.hoisted(() => vi.fn())
const get = vi.hoisted(() => vi.fn())
const put = vi.hoisted(() => vi.fn())
vi.mock('@/api/client', () => ({ apiPost: post, apiGet: get, apiPut: put, apiDelete: vi.fn() }))

import type { Device } from '@/api/types'
import { useConfirm } from '@/composables/useConfirm'
import { useDevicesStore } from '@/stores/devices'
import { useGatewayStore } from '@/stores/gateway'
import { useNetworksStore } from '@/stores/networks'
import NetworkManagerDialog from './NetworkManagerDialog.vue'

const rf = { freq_hz: 868_200_000, bw_khz_x10: 1250, sf: 7, cr_den: 5, sync_word: 18, tx_power_dbm: 14, preamble: 8 }
const network = {
  id: 'n1', name: 'Track', kind: 'rf', region: 'EU868', channel_id: 2, gateway_mac: 'GW', rf_config: rf,
}
const passthrough = { template: '<div><slot /></div>' }

/** The host answers the next task with this result. */
let taskId = 0
function answer(result: Record<string, unknown>) {
  post.mockImplementationOnce(async () => {
    const task = { id: ++taskId, name: 'rf_migration', state: 'running', meta: {} }
    const gateway = useGatewayStore()
    gateway.applyTask(task as never)
    queueMicrotask(() => gateway.applyTask({ ...task, state: 'done', result } as never))
    return { ok: true, task }
  })
}

async function open() {
  await useNetworksStore().load()
  await useNetworksStore().loadChannels()
  const w = mount(NetworkManagerDialog, {
    props: { open: false },
    global: {
      stubs: {
        Dialog: passthrough, DialogContent: passthrough, DialogDescription: passthrough,
        DialogFooter: passthrough, DialogHeader: passthrough, DialogTitle: passthrough,
      },
    },
  })
  await w.setProps({ open: true })
  await flushPromises()
  return w
}
type Dialog = Awaited<ReturnType<typeof open>>
const rename = (w: Dialog) =>
  w.findAll('input').find((i) => i.element.value === 'Track')!.setValue('Track 1')
const channel = (w: Dialog, start: string) =>
  w.findAll('option').find((o) => o.text().startsWith(start))!.setValue()
const save = async (w: Dialog) => {
  await w.findAll('button').find((b) => b.text().startsWith('Save') && b.attributes('disabled') === undefined)!
    .trigger('click')
  await flushPromises()
}

async function saveAndConfirm() {
  const w = await open()
  // Saving is possible once something has changed.
  await rename(w)
  await save(w)
  useConfirm().accept()
  await flushPromises()
  return w
}
const press = async (w: Dialog, label: string) => {
  await w.findAll('button').find((b) => b.text() === label)!.trigger('click')
  await flushPromises()
}
const bodies = () => post.mock.calls.map((c) => c[1])

/** What the host reports; ``actual`` is what the gateway runs on. */
function host(actual: Record<string, unknown> | null) {
  setActivePinia(createPinia())
  post.mockReset()
  put.mockReset()
  put.mockResolvedValue({ ok: true })
  get.mockImplementation(async (url: string) => ({
    ok: true,
    networks: [network],
    gateways: url.includes('gateways') && actual
      ? [{ ident_mac: 'GW', state: 'bound', network_id: 'n1', rf_config_actual: actual }]
      : [],
    regions: { EU868: [
      { ...rf, id: 2, name: 'Alt-1' }, { ...rf, id: 3, name: 'Alt-2', freq_hz: 866_600_000 },
    ] },
    retired: {}, channels: [], backups: [],
  }))
}

describe('another channel', () => {
  it('is not stored before the gateway has it', async () => {
    host(rf)
    const w = await open()
    await channel(w, '3')
    await save(w)
    expect(put).not.toHaveBeenCalled()
    useConfirm().decline()
    await flushPromises()
    expect(put).not.toHaveBeenCalled()
    expect(post).not.toHaveBeenCalled()

    answer({ ok: false, stage: 'missing', missing: ['M2'], per_device: [], summary: {} })
    await save(w)
    useConfirm().accept()
    await flushPromises()
    expect(put).not.toHaveBeenCalled()
    expect(bodies()).toEqual([{ region: 'EU868', channel_id: 3, stop_if_missing: true }])
    answer({ ok: true, stage: 'done', missing: ['M2'], per_device: [], summary: {} })
    await press(w, 'Change the others')
    expect(bodies()[1]).toEqual({ region: 'EU868', channel_id: 3, stop_if_missing: false })
  })

  it('is not stored with a new name either', async () => {
    host(rf)
    const w = await open()
    await rename(w)
    await channel(w, '3')
    await save(w)
    expect(put.mock.calls.map((c) => c[1])).toEqual([{ name: 'Track 1' }])
    useConfirm().decline()
  })

  it.each([
    ['no gateway is attached', null],
    ['the gateway is on it already', { ...rf, freq_hz: 866_600_000 }],
  ])('is stored at once when %s', async (_when, actual) => {
    host(actual)
    const w = await open()
    await channel(w, '3')
    await save(w)
    expect(put.mock.calls.map((c) => c[1])).toEqual([{ name: 'Track', channel_id: 3 }])
    expect(post).not.toHaveBeenCalled()
  })
})

describe('a channel change with a device that does not answer', () => {
  beforeEach(() => {
    host({ ...rf, freq_hz: 867_700_000 })
    useDevicesStore().devices = [{ addr: 'M1', name: 'Gate 1' }, { addr: 'M2', name: '' }] as unknown as Device[]
    answer({ ok: false, stage: 'missing', missing: ['M1', 'M2'], per_device: [], summary: {} })
  })

  it('names the devices, asks again, and then changes the others', async () => {
    const w = await saveAndConfirm()
    expect(bodies()).toEqual([{ target_rf_config: rf, stop_if_missing: true }])
    expect(w.find('[role=alert]').text()).toContain('Not answering: Gate 1, M2.')

    answer({ ok: false, stage: 'missing', missing: ['M2'], per_device: [], summary: {} })
    await press(w, 'Ask again')
    expect(w.find('[role=alert]').text()).toContain('Not answering: M2.')

    answer({ ok: true, stage: 'done', missing: ['M2'], per_device: [{ mac: 'M1', status: 'verified' }], summary: {} })
    await press(w, 'Change the others')
    expect(w.find('[role=alert]').exists()).toBe(false)
    expect(bodies().map((b) => b.stop_if_missing)).toEqual([true, true, false])
  })

  it('starts nothing after "Cancel"', async () => {
    const w = await saveAndConfirm()
    await w.find('[role=alert]').findAll('button').find((b) => b.text() === 'Cancel')!.trigger('click')
    expect(w.find('[role=alert]').exists()).toBe(false)
    expect(post).toHaveBeenCalledTimes(1)
  })
})
