// What the Network Manager sends when a network is saved.

import { describe, expect, it } from 'vitest'

import type { NetworkSummary } from '@/api/types'
import { networkUpdateBody } from './networkUpdate'

function net(over: Partial<NetworkSummary> = {}): NetworkSummary {
  return {
    id: 'n1', name: 'Track', kind: 'rf', gateway_mac: null, region: 'EU868',
    channel_id: 3, rf_config: { freq_hz: 868_700_000 }, created_ts: null, ...over,
  }
}

describe('networkUpdateBody', () => {
  it('renaming a network does not touch its channel', () => {
    // The host resolves a channel number to a frequency on every save. If the
    // table has changed since the network was set up, a number sent along with
    // a new name would move the network.
    expect(networkUpdateBody(net(), { name: 'New name', region: 'EU868', channelId: 3 }))
      .toEqual({ name: 'New name' })
  })

  it('sends a channel the operator picked', () => {
    expect(networkUpdateBody(net(), { name: 'Track', region: 'EU868', channelId: 2 }))
      .toEqual({ name: 'Track', channel_id: 2 })
    expect(networkUpdateBody(net({ channel_id: null }), { name: 'Track', region: 'EU868', channelId: 1 }))
      .toEqual({ name: 'Track', channel_id: 1 })
  })

  it('sends null when the operator picked "custom"', () => {
    expect(networkUpdateBody(net(), { name: 'Track', region: 'EU868', channelId: null }))
      .toEqual({ name: 'Track', channel_id: null })
  })

  it('sends the channel with a new region, where the number means another frequency', () => {
    expect(networkUpdateBody(net(), { name: 'Track', region: 'US915', channelId: 3 }))
      .toEqual({ name: 'Track', region: 'US915', channel_id: 3 })
  })

  it('accepts a channel number stored as text', () => {
    expect(networkUpdateBody(net({ channel_id: '3' }), { name: 'Track', region: 'EU868', channelId: 3 }))
      .toEqual({ name: 'Track' })
  })
})
