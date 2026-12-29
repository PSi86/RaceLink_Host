// Fetching devices from a frequency that is no longer offered: the Pair
// Assistant accepts it as the devices' current setting, never as a target.

import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const { post, get } = vi.hoisted(() => ({ post: vi.fn(), get: vi.fn() }))
vi.mock('@/api/client', () => ({
  apiPost: post, apiGet: get, apiPut: vi.fn(), apiDelete: vi.fn(),
}))

import { useGatewaysStore } from '@/stores/gateways'
import { useNetworksStore } from '@/stores/networks'
import OnboardingWizardDialog from './OnboardingWizardDialog.vue'

const rf = { bw_khz_x10: 1250, sf: 7, cr_den: 5, sync_word: 18, tx_power_dbm: 14, preamble: 8 }
const passthrough = { template: '<div><slot /></div>' }

async function openCase(letter: string) {
  const wrapper = mount(OnboardingWizardDialog, {
    props: { open: false },
    global: {
      stubs: {
        Dialog: passthrough, DialogContent: passthrough, DialogDescription: passthrough,
        DialogFooter: passthrough, DialogHeader: passthrough, DialogTitle: passthrough,
      },
    },
  })
  await wrapper.setProps({ open: true })
  await flushPromises()
  await wrapper.findAll('button').find((b) => b.text().startsWith(`${letter} —`))!.trigger('click')
  return wrapper
}

beforeEach(() => {
  vi.clearAllMocks()
  setActivePinia(createPinia())
  post.mockResolvedValue({ ok: true, task: { id: 1, name: 'x' } })
  get.mockResolvedValue({ ok: true, rf_config: { freq_hz: 868_200_000, ...rf } })
  const networks = useNetworksStore()
  networks.channelsByRegion = {
    EU868: [
      { id: 1, name: 'Default', freq_hz: 867_700_000, ...rf },
      { id: 2, name: 'Alt-1', freq_hz: 868_200_000, ...rf },
    ],
  }
  networks.retiredByRegion = { EU868: [{ name: 'Alt-2', freq_hz: 868_700_000, ...rf }] }
})

describe('OnboardingWizardDialog', () => {
  it('moves devices from a retired frequency to the gateway\'s channel', async () => {
    const wrapper = await openCase('B')
    const [, oldChannel, , newChannel] = wrapper.findAll('select')
    const retired = oldChannel!.findAll('option').find((o) => o.text().includes('868.700'))!
    await retired.setValue()
    expect(wrapper.text()).toContain('868.700 MHz · SF7')
    // Its old name now belongs to another frequency.
    expect(wrapper.text()).not.toContain('Alt-2')
    // Not a target.
    expect(newChannel!.text()).not.toContain('868.700')

    await wrapper.findAll('button').find((b) => b.text() === 'Start migration')!.trigger('click')
    await flushPromises()
    expect(post.mock.calls[0]![1]).toEqual({
      case: 'B',
      params: {
        old_rf_config: { freq_hz: 868_700_000, ...rf },
        new_rf_config: { freq_hz: 868_200_000, ...rf },
        network_id: null,
        target_macs: null,
      },
    })
  })

  it('still sends a numbered channel', async () => {
    const wrapper = await openCase('B')
    const [, oldChannel] = wrapper.findAll('select')
    await oldChannel!.findAll('option').find((o) => o.text().includes('867.700'))!.setValue()
    await wrapper.findAll('button').find((b) => b.text() === 'Start migration')!.trigger('click')
    await flushPromises()
    expect(post.mock.calls[0]![1].params.old_rf_config).toEqual({ freq_hz: 867_700_000, ...rf })
  })

  it('does not send the gateway to a retired frequency', async () => {
    const wrapper = await openCase('C')
    expect(wrapper.findAll('select')[1]!.text()).toContain('868.200')
    expect(wrapper.findAll('select')[1]!.text()).not.toContain('868.700')
  })

  describe('with two gateways', () => {
    beforeEach(() => {
      const record = (ident: string, id: string, name: string) => ({
        ident_mac: ident, state: 'bound' as const, network_id: id, network_name: name, token: '',
      })
      useNetworksStore().networks = [
        { id: 'a', name: 'Track', kind: 'rf' }, { id: 'b', name: 'Start', kind: 'rf' },
      ] as never
      const gateways = useGatewaysStore()
      gateways.records = {
        GWA: record('GWA', 'a', 'Track'), GWB: record('GWB', 'b', 'Start'),
        'ETH:c': record('ETH:c', 'c', 'Pit Lane'),
      }
      get.mockImplementation((url: string) => Promise.resolve({
        ok: true, rf_config: { freq_hz: url.includes('GWB') ? 868_200_000 : 867_700_000, ...rf },
      }))
    })

    it.each([['B', 'Start migration'], ['C', 'Align gateway']])('case %s asks for the network', async (letter, go) => {
      const wrapper = await openCase(letter)
      const button = () => wrapper.findAll('button').find((b) => b.text() === go)!
      const choice = wrapper.find('[data-test=network]')
      expect(choice.text()).toContain('Track')
      expect(choice.text()).not.toContain('Pit Lane')
      if (letter === 'B') {
        await wrapper.findAll('select')[2]!.findAll('option').find((o) => o.text().includes('868.700'))!.setValue()
      }
      expect(button().attributes('disabled')).toBeDefined()

      await choice.setValue('b')
      await flushPromises()
      expect(get).toHaveBeenLastCalledWith('/api/gateways/GWB/rf_config')
      expect(button().attributes('disabled')).toBeUndefined()
      await button().trigger('click')
      await flushPromises()
      const { params } = post.mock.calls[0]![1]
      expect(params.network_id).toBe('b')
      expect((params.new_rf_config ?? params.device_rf_config).freq_hz).toBe(868_200_000)
    })
  })

  it('does not ask while there is one gateway', async () => {
    const wrapper = await openCase('B')
    expect(wrapper.find('[data-test=network]').exists()).toBe(false)
  })
})
