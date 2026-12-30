import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { Device, SpecialFunctionMeta, SpecialOptionMeta, TaskSnapshot, TaskWait } from '@/api/types'
import SpecialsActionRow from '@/components/modals/SpecialsActionRow.vue'
import SpecialsOptionRow from '@/components/modals/SpecialsOptionRow.vue'
import { useToast } from '@/composables/useToast'
import { useGatewayStore } from './gateway'
import { useSpecialsStore } from './specials'

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('@/api/client', () => ({ apiGet: api.get, apiPost: api.post, withBasePath: (p: string) => p }))

const option = { key: 'bri', label: 'Brightness', option: 5, min: 0, max: 255 } as unknown as SpecialOptionMeta
const device = (bri: number) => ({ addr: 'M1', name: 'Gate 1', bri }) as unknown as Device
const saving = (more: Partial<TaskSnapshot> = {}) =>
  ({ id: 8, name: 'special_config', state: 'running', meta: { mac: 'M1', key: 'bri' }, waits: [], ...more }) as TaskSnapshot
const attempt = (round: number): TaskWait => ({
  gateway_id: 'GW', kind: 'reply', round, rounds: 3, answered: 0, expected: 1, window_s: 6, remaining_s: 6, done: false,
})

describe('saving a node setting', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.useFakeTimers()
    api.post.mockResolvedValue({ ok: true, task: saving() })
    api.get.mockResolvedValue({ ok: true, devices: [device(30)] })
    useGatewayStore().applyTask({ ...saving(), id: 7, state: 'done' })
    return () => vi.useRealTimers()
  })

  async function save() {
    const specials = useSpecialsStore()
    specials.openFor(device(10))
    const row = mount(SpecialsOptionRow, { props: { option, device: device(10) } })
    await specials.sendOption(option, 30)
    useGatewayStore().applyTask(saving({ waits: [attempt(1)] }))
    await flushPromises()
    return { specials, row, live: () => specials.liveEntry('M1', 'bri') }
  }

  it('does not call the value that of the device while the device has not answered', async () => {
    const { row, live } = await save()
    expect(row.text()).toContain('Waiting for the answer, attempt 1 of 3')
    useGatewayStore().applyTask(saving({ waits: [attempt(3)] }))
    vi.advanceTimersByTime(17_000)
    await flushPromises()
    expect(live()?.status).toBe('saving')
    expect(row.text()).toContain('No answer yet, attempt 3 of 3')
    expect(row.text()).not.toContain('device: 30')
    expect(row.text()).not.toContain('Import device')
  })

  it('shows it when the device has confirmed it', async () => {
    const { specials, live, row } = await save()
    useGatewayStore().applyTask(saving({ state: 'done', result: {} }))
    await flushPromises()
    expect(live()).toEqual({ status: 'ok', value: 30 })
    await row.setProps({ device: specials.currentDevice! })
    expect(row.text()).toContain('device: 30 ✓')
  })

  it('says so when the device never confirmed it, and offers no value to import', async () => {
    const { live, row } = await save()
    useGatewayStore().applyTask(saving({ state: 'error', last_error: 'timeout' }))
    await flushPromises()
    expect(live()).toEqual({ status: 'unconfirmed' })
    expect(row.text()).toContain('not confirmed by the device')
    expect(row.text()).toContain('Read device')
    expect(row.text()).not.toContain('Import device')
    expect(useToast().queue.value.at(-1)?.message).toContain('Gate 1 did not confirm "Brightness"')
  })

  it('leaves a value alone that was read in the meantime', async () => {
    const { specials, live } = await save()
    specials.close()
    specials.openFor(device(10))
    specials.liveValues['M1::bri'] = { status: 'ok', value: 10 }
    useGatewayStore().applyTask(saving({ state: 'done', result: {} }))
    await flushPromises()
    expect(live()).toEqual({ status: 'ok', value: 10 })
  })
})

describe('sending a start block control', () => {
  it('does not say "Sent" when the start block has not confirmed it', async () => {
    setActivePinia(createPinia())
    const fn = { key: 'startblock_control', label: 'Startblock Control', vars: [] } as unknown as SpecialFunctionMeta
    useSpecialsStore().openFor(device(10))
    const row = mount(SpecialsActionRow, { props: { fn, optionsByKey: {}, device: device(10) } })
    const send = async (problem: string | null) => {
      api.post.mockResolvedValue({ ok: true, result: { sent: [], problem } })
      await row.find('button').trigger('click')
      await flushPromises()
      return useToast().queue.value.at(-1)
    }
    expect(await send(null)).toMatchObject({ variant: 'info', message: 'Sent Startblock Control.' })
    expect(await send('no confirmation from the start block for slot 1')).toMatchObject({
      variant: 'error',
      message: 'Startblock Control: no confirmation from the start block for slot 1.',
    })
  })
})
