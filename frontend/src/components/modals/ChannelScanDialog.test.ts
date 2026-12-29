// The channel scan and the frequencies that are no longer offered: a full scan
// covers them without the operator having to know about them, and the result
// mentions them in detail only if somebody answered there.

import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const post = vi.hoisted(() => vi.fn())
vi.mock('@/api/client', () => ({
  apiPost: post, apiGet: vi.fn(), apiPut: vi.fn(), apiDelete: vi.fn(),
}))

import { useGatewayStore } from '@/stores/gateway'
import { useGatewaysStore } from '@/stores/gateways'
import { useNetworksStore } from '@/stores/networks'
import ChannelScanDialog from './ChannelScanDialog.vue'

const rf = { bw_khz_x10: 1250, sf: 7, cr_den: 5, sync_word: 18, tx_power_dbm: 14, preamble: 8 }
const passthrough = { template: '<div><slot /></div>' }

function row(over: Record<string, unknown>) {
  return { channel_id: 1, channel_name: 'Default', retired: false, rf_config: {},
           responders: [], known: [], unknown: [], error: null, ...over }
}

async function openDialog() {
  const wrapper = mount(ChannelScanDialog, {
    props: { open: false },
    global: {
      stubs: {
        Dialog: passthrough, DialogContent: passthrough, DialogDescription: passthrough,
        DialogFooter: passthrough, DialogHeader: passthrough, DialogTitle: passthrough,
      },
    },
  })
  await wrapper.setProps({ open: true })
  return wrapper
}

function startButton(wrapper: Awaited<ReturnType<typeof openDialog>>) {
  return wrapper.findAll('button').find((b) => b.text() === 'Start scan')!
}

beforeEach(() => {
  setActivePinia(createPinia())
  post.mockResolvedValue({ ok: true })
  const networks = useNetworksStore()
  networks.channelsByRegion = {
    EU868: [
      { id: 1, name: 'Default', freq_hz: 867_700_000, ...rf },
      { id: 2, name: 'Alt-1', freq_hz: 868_200_000, ...rf },
    ],
  }
  networks.retiredByRegion = { EU868: [{ name: 'Alt-2', freq_hz: 868_700_000, ...rf }] }
  useGatewaysStore().records = { 'GW-A': { ident_mac: 'GW-A', state: 'bound' } as never }
})

describe('ChannelScanDialog', () => {
  it('leaves the choice to the host while every channel is ticked', async () => {
    const wrapper = await openDialog()
    await startButton(wrapper).trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    expect(post.mock.calls[0]![1]).toEqual({ region: 'EU868', identify_dwell_s: 2 })
  })

  it('sends the channels when the operator unticks one', async () => {
    const wrapper = await openDialog()
    await wrapper.findAll('input[type="checkbox"]')[1]!.setValue(false)
    await startButton(wrapper).trigger('click')
    await flushPromises()
    expect(post.mock.calls[0]![1]).toEqual({
      region: 'EU868', channel_ids: [1], identify_dwell_s: 2,
    })
  })

  it('does not offer a retired frequency as a channel', async () => {
    const wrapper = await openDialog()
    expect(wrapper.findAll('input[type="checkbox"]')).toHaveLength(2)
  })

  async function showResult(rows: unknown[], over: Record<string, unknown> = {}) {
    const wrapper = await openDialog()
    useGatewayStore().task = {
      name: 'channel_scan', state: 'done',
      result: { ok: true, gateway_id: 'GW-A', region: 'EU868', channels_scanned: [1],
                channels_result: rows, all_known: [], all_unknown: [],
                summary: { channels: rows.length, responders_total: 0, known_count: 0, unknown_count: 0 }, ...over },
    } as never
    await flushPromises()
    return wrapper
  }

  it('sums up retired frequencies where nobody answered in one line', async () => {
    const wrapper = await showResult([
      row({}),
      row({ channel_id: null, channel_name: '868.700 MHz', retired: true }),
      row({ channel_id: null, channel_name: '869.200 MHz', retired: true }),
    ])
    expect(wrapper.findAll('tbody tr')).toHaveLength(1)
    expect(wrapper.text()).toContain('868.700 MHz, 869.200 MHz')
  })

  it('shows a retired frequency where a device answered, or that failed', async () => {
    const wrapper = await showResult([
      row({}),
      row({ channel_id: null, channel_name: '868.700 MHz', retired: true,
            responders: ['AABBCC111111'], known: [{ mac: 'AABBCC111111', name: 'Gate 7' }] }),
      row({ channel_id: null, channel_name: '869.200 MHz', retired: true, error: 'BAD_RANGE' }),
    ])
    const rows = wrapper.findAll('tbody tr')
    expect(rows).toHaveLength(3)
    expect(rows[1]!.text()).toContain('868.700 MHz')
    expect(rows[1]!.text()).toContain('no longer offered')
    expect(rows[1]!.text()).toContain('Gate 7')
    expect(rows[1]!.text()).not.toContain('null')
    expect(rows[2]!.text()).toContain('BAD_RANGE')
  })

  it('says that a race has ended the scan', async () => {
    const wrapper = await showResult([row({ error: 'not finished' })], { stopped: true })
    expect(wrapper.text()).toContain('stopped because a race has begun')
    expect((await showResult([row({})])).text()).not.toContain('race')
  })

  it('says what went wrong with the gateway', async () => {
    const wrapper = await showResult([row({})], { ok: false, error: 'Unplug it and plug it in again.' })
    expect(wrapper.text()).toContain('Unplug it and plug it in again.')
  })
})
