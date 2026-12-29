// "Forget master MAC" takes several confirmed messages. The page says what has
// come of it, not that it was sent.

import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const post = vi.hoisted(() => vi.fn())
vi.mock('@/api/client', () => ({ apiPost: post, apiGet: vi.fn() }))

import { useToast } from '@/composables/useToast'
import { useDevicesStore } from '@/stores/devices'
import { useGatewayStore } from '@/stores/gateway'
import { useNodeConfigStore } from '@/stores/node_config'
import NodeConfigToolbar from './NodeConfigToolbar.vue'

describe('NodeConfigToolbar', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    useToast().queue.value = []
  })

  async function forget(end: Record<string, unknown>) {
    const gateway = useGatewayStore()
    const task = { id: 5, name: 'forget_master', state: 'running', meta: { mac: 'M1' } }
    post.mockResolvedValue({ ok: true, task })
    useNodeConfigStore().commands = [{ value: '0x02:1', option: 2, data0: 1, label: 'Forget master MAC' }] as never
    useDevicesStore().selected = new Set(['M1'])
    const w = mount(NodeConfigToolbar)
    await flushPromises()
    await w.find('button').trigger('click')
    gateway.applyTask(task as never)
    await flushPromises()
    expect(useToast().queue.value).toEqual([])
    gateway.applyTask({ ...task, ...end } as never)
    await flushPromises()
    return useToast().queue.value.map((t) => [t.variant, t.message])
  }

  it.each([
    [{ state: 'done', result: { mac: 'M1' } }, 'info', 'Forget master MAC: confirmed by the device.'],
    [
      { state: 'error', last_error: 'RuntimeError: the device did not answer' },
      'error', 'Forget master MAC: the device did not answer',
    ],
  ])('waits for the result', async (end, variant, message) => {
    expect(await forget(end)).toEqual([[variant, message]])
  })
})
