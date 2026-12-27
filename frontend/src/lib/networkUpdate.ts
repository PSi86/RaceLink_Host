import type { NetworkSummary } from '@/api/types'

export interface NetworkDraft {
  name: string
  region: string
  channelId: number | null
}

/** The stored channel number, which may arrive as text. */
export function channelNumber(net: Pick<NetworkSummary, 'channel_id'>): number | null {
  return net.channel_id == null ? null : Number(net.channel_id)
}

/**
 * Body of ``PUT /api/networks/{id}`` for an edited RF network.
 *
 * Region and channel are sent only if the operator changed them. The host
 * resolves a channel number to radio settings on every save, so a number that
 * is merely sent along with a new name could move the network. A new region
 * always comes with the channel, because the same number means another
 * frequency there. ``null`` means "custom": the host keeps the settings.
 */
export function networkUpdateBody(
  net: NetworkSummary,
  draft: NetworkDraft,
): Record<string, unknown> {
  const body: Record<string, unknown> = { name: draft.name }
  const regionChanged = (net.region || 'EU868') !== draft.region
  if (regionChanged) body.region = draft.region
  if (regionChanged || channelNumber(net) !== draft.channelId) {
    body.channel_id = draft.channelId
  }
  return body
}
