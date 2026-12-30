// The table shows the effect, brightness and flags that were sent, and says so
// until the device has reported them.

import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/client', () => ({ apiPost: vi.fn(), apiGet: vi.fn() }))

import { useDevicesStore } from '@/stores/devices'
import DeviceTable from './DeviceTable.vue'

const DEVICE = {
  addr: 'A1B2C3000201', name: 'Arch', dev_type: 12, dev_type_name: 'WLED_Rev4', groupId: 0,
  flags: 5, configByte: 0, presetId: 0, effectId: 9, brightness: 90, dimmed: false,
  voltage_mV: 7950, node_rssi: -40, node_snr: 9, host_rssi: -40, host_snr: 9,
  version: 14, online: true, last_seen_ts: 1, caps: 12,
}

describe('DeviceTable', () => {
  beforeEach(() => setActivePinia(createPinia()))

  /** The headers of the columns with a mark, for a device with these fields. */
  function marked(more: Record<string, unknown>) {
    useDevicesStore().devices = [{ ...DEVICE, ...more }] as never
    const w = mount(DeviceTable, { global: { stubs: { SpecialsLinkButton: true } } })
    const headers = w.findAll('thead th').map((h) => h.text())
    const cells = w.findAll('tbody tr')[0].findAll('td')
    expect(cells).toHaveLength(headers.length)
    return headers.filter((_h, i) => cells[i].find('[title^="Not confirmed"]').exists())
  }

  it('marks what the device has not reported yet', () => {
    expect(marked({ unconfirmed: ['flags', 'effectId', 'brightness'] })).toEqual(['Flags', 'Effect', 'Bright'])
    expect(marked({ unconfirmed: ['brightness'] })).toEqual(['Bright'])
  })

  it('marks a device that is offline as well', () => {
    expect(marked({ unconfirmed: ['effectId'], online: false })).toEqual(['Effect'])
  })

  it('marks nothing else', () => {
    expect(marked({ unconfirmed: [] })).toEqual([])
    expect(marked({})).toEqual([])
  })
})
