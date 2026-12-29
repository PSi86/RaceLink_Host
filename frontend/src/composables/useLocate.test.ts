// "Locate" makes a device flash. The device does not confirm it, so the page
// can only say that the message was sent, or why it was not.

import { beforeEach, describe, expect, it, vi } from 'vitest'

const post = vi.hoisted(() => vi.fn())
vi.mock('@/api/client', () => ({ apiPost: post }))

import { useLocate } from './useLocate'
import { useToast } from './useToast'

describe('useLocate', () => {
  const toast = useToast()
  const said = () => toast.queue.value.map((t) => [t.variant, t.message])
  beforeEach(() => {
    toast.queue.value = []
    post.mockReset()
  })

  it.each([
    [{ ok: true, count: 1, failed: [] }, 'info', 'Locate sent to Gate 1.'],
    [
      { ok: true, count: 0, failed: [{ mac: 'M1', error: 'no gateway for this device, nothing was sent' }] },
      'error', 'Gate 1 not located: no gateway for this device, nothing was sent',
    ],
    [{ ok: true, count: 0 }, 'error', 'Gate 1 not located: nothing was sent'],
    [{ ok: false, error: 'busy' }, 'error', 'Gate 1 not located: busy'],
  ])('says what has happened', async (answer, variant, message) => {
    post.mockResolvedValue(answer)
    await useLocate().locate('M1', 'Gate 1')
    expect(post).toHaveBeenCalledWith('/api/devices/indicate', { macs: ['M1'] })
    expect(said()).toEqual([[variant, message]])
  })

  it('sends once while the first click is on its way', async () => {
    let answer = (_: unknown) => {}
    post.mockReturnValue(new Promise((r) => (answer = r)))
    const { locate, locating } = useLocate()
    const first = locate('M1', '')
    await locate('M1', '')
    expect(locating.value.has('M1')).toBe(true)
    answer({ ok: true, count: 1 })
    await first
    expect(locating.value.has('M1')).toBe(false)
    expect(post).toHaveBeenCalledTimes(1)
    expect(said()).toEqual([['info', 'Locate sent to M1.']])
  })
})
