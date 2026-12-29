import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { describe, expect, it } from 'vitest'

import type { GatewayBindRecord, TaskSnapshot, TaskWait } from '@/api/types'
import WaitRow from '@/components/WaitRow.vue'
import { useTaskWaits } from '@/composables/useTaskWaits'
import { useGatewayStore } from '@/stores/gateway'
import { useGatewaysStore } from '@/stores/gateways'
import { waitAnimation, waitText } from './taskWait'

const wait = (w: Partial<TaskWait>): TaskWait => ({
  gateway_id: 'AA', round: 1, rounds: 3, answered: 0, window_s: 2, remaining_s: 2, done: false, ...w,
})
const sending = { window_s: null, remaining_s: null }

describe('waitText', () => {
  it('says what the search is doing', () => {
    expect(waitText(wait(sending))).toBe('Asking…')
    expect(waitText(wait({}))).toBe('No answer yet, waiting up to 2 s')
    expect(waitText(wait({ window_s: 2.5 }))).toBe('No answer yet, waiting up to 2.5 s')
    expect(waitText(wait({ answered: 4, window_s: 0.6 }))).toBe('4 answered, waiting for more')
    expect(waitText(wait({ answered: 5, round: 2, ...sending }))).toBe('5 answered, asking again')
    expect(waitText(wait({ answered: 5, round: 2 }))).toBe('5 answered, asking again')
    expect(waitText(wait({ answered: 5, round: 2, done: true, ...sending }))).toBe('5 answered')
    expect(waitText(wait({ done: true, ...sending }))).toBe('No answer')
  })
})

describe('waitAnimation', () => {
  it('starts where the host is', () => {
    expect(waitAnimation(wait({}))).toEqual({ animationDuration: '2.000s', animationDelay: '0.000s' })
    expect(waitAnimation(wait({ remaining_s: 0.5 }))).toEqual({ animationDuration: '2.000s', animationDelay: '-1.500s' })
    expect(waitAnimation(wait({ remaining_s: 0 }))?.animationDelay).toBe('-2.000s')
  })
  it('does not run while nothing runs out', () => {
    expect(waitAnimation(wait(sending))).toBeNull()
  })
})

describe('useTaskWaits', () => {
  it('names the networks, also an Ethernet one with its lower-case id', () => {
    setActivePinia(createPinia())
    const gateways = useGatewaysStore()
    for (const [ident_mac, network_name] of [['ETH:70b5c00c', 'Pit Lane'], ['9C:13', 'Alpha']]) {
      gateways.applyRecord({ ident_mac, network_name, state: 'bound' } as GatewayBindRecord)
    }
    useGatewayStore().applyTask({
      name: 'discover', state: 'running', meta: {},
      waits: ['ETH:70b5c00c', 'F8:5B:8F:88', '9C:13'].map((gateway_id) => wait({ gateway_id })),
    } as TaskSnapshot)
    expect(useTaskWaits().value.map((w) => w.name)).toEqual(['Alpha', 'Gateway 8F88', 'Pit Lane'])
  })
})

describe('WaitRow', () => {
  const bar = (w: TaskWait) => mount(WaitRow, { props: { name: 'Track', wait: w } }).find('[data-bar]')

  it('is full while the question is sent, runs while waiting, and is empty at the end', () => {
    expect(bar(wait(sending)).classes()).not.toContain('running')
    expect(bar(wait({ remaining_s: 1 })).classes()).toContain('running')
    expect(bar(wait({ remaining_s: 1 })).attributes('style')).toContain('animation-delay: -1s')
    expect(bar(wait({ done: true, ...sending })).exists()).toBe(false)
  })

  it('starts over with every report, because a running animation keeps its old times', async () => {
    const row = mount(WaitRow, { props: { name: 'Track', wait: wait({}) } })
    const before = row.find('[data-bar]').element
    await row.setProps({ wait: wait({ answered: 1, window_s: 0.6, remaining_s: 0.6 }) })
    expect(row.find('[data-bar]').element).not.toBe(before)
  })
})
