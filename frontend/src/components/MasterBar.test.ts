// The pill of a gateway names its firmware only if it does not fit the host.

import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/client', () => ({ apiPost: vi.fn(), apiGet: vi.fn() }))

import { useGatewaysStore } from '@/stores/gateways'
import MasterBar from './MasterBar.vue'

const MAC = 'AA:BB:CC:DD:EE:FF'

/** The pill after the host has sent this with the ``master`` event. */
function pill(gateway_version: string | null, gateway_version_state: string | null) {
  const gateways = useGatewaysStore()
  gateways.applyRecord({
    ident_mac: MAC, state: 'bound', network_id: 'n1', network_name: 'Track', token: '',
  } as never)
  gateways.applyMasterMap({
    default_network_id: 'n1',
    networks: [{ network_id: 'n1', state: 'IDLE', gateway_version, gateway_version_state }],
  } as never)
  const el = mount(MasterBar).find(`span[title^="Gateway ${MAC}"]`)
  return { text: el.text(), title: el.attributes('title') ?? '' }
}

describe('MasterBar', () => {
  beforeEach(() => setActivePinia(createPinia()))

  it('names the firmware in the tooltip only, as long as it fits', () => {
    const { text, title } = pill('1.0.0', 'ok')
    expect(text).toBe('Track')
    expect(title).toContain('Firmware: 1.0.0')
  })

  it('names a firmware that does not fit', () => {
    expect(pill('1.0.3', 'older').text).toBe('Track · firmware 1.0.3, older')
    expect(pill(null, 'older').text).toBe('Track · firmware before 1.0')
  })

  it('says nothing about a gateway that has not reported', () => {
    expect(pill(null, 'unknown').text).toBe('Track')
    expect(pill(null, null).title).not.toContain('Firmware')
  })
})
