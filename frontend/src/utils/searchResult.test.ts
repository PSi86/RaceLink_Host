import { describe, expect, it } from 'vitest'

import type { Device, FoundDevice } from '@/api/types'
import { assignState, assignText, groupFits, needsGroup, networksOf, outcomeText } from './searchResult'

function found(over: Partial<FoundDevice>): FoundDevice {
  return {
    addr: '90706900001A', name: 'Gate 1', network_id: 'a', known: true,
    reported: 0, group_before: 0, group: 0, outcome: 'unchanged', ...over,
  }
}

describe('outcomeText', () => {
  it.each([
    [{ outcome: 'unchanged' }, 'Unchanged'],
    [{ outcome: 'joined', known: false, group_before: null }, 'New device'],
    [{ outcome: 'joined', known: false, group_before: null, reported: 5, group: 5 }, 'New device. Listed in the group it is in'],
    [{ outcome: 'joined', reported: 5, group: 5 }, 'Listed in the group it is in'],
    [{ outcome: 'set', group_before: 12, group: 12 }, 'Had no group, got its group back'],
    [{ outcome: 'set', group_before: 12, group: 12, reported: 5 }, 'Moved to group 12'],
    [{ outcome: 'set', group_before: 12, group: 8 }, 'Moved to group 8'],
    [{ outcome: 'set', reported: 5 }, 'Taken out of group 5, which is not its group here'],
    [{ outcome: 'no_such_group', reported: 20 }, 'Group 20 does not exist here, left as it is'],
  ] as const)('%o', (over, text) => {
    expect(outcomeText(found(over))).toBe(text)
  })

  it('does not claim what the device has not confirmed', () => {
    expect(outcomeText(found({ outcome: 'not_confirmed', group: 12 }))).toContain('Has not confirmed group 12')
    expect(outcomeText(found({ outcome: 'not_sent', group: 12 }))).toContain('was not sent yet')
  })
})

describe('needsGroup', () => {
  it('is only a device without a number and without a group', () => {
    expect(needsGroup(found({}))).toBe(true)
    expect(needsGroup(found({ reported: 20, outcome: 'no_such_group' }))).toBe(false)
    expect(needsGroup(found({ group: 12, outcome: 'set' }))).toBe(false)
    expect(needsGroup(found({ group: 12, outcome: 'not_confirmed' }))).toBe(false)
  })
})

describe('networks', () => {
  it('counts each network once and leaves out unknown ones', () => {
    expect(networksOf([{ network_id: 'a' }, { network_id: null }, { network_id: 'a' }])).toEqual(['a'])
  })

  it('offers only groups the devices can be in', () => {
    const [none, empty, a, b] = [
      { id: 0, network_id: null }, { id: 1, network_id: null },
      { id: 2, network_id: 'a' }, { id: 3, network_id: 'b' },
    ]
    const fitting = (nets: string[]) => [none, empty, a, b].filter((g) => groupFits(g!, nets)).map((g) => g!.id)
    expect(fitting(['a'])).toEqual([0, 1, 2])
    expect(fitting(['a', 'b'])).toEqual([0])
    expect(fitting([])).toEqual([0, 1, 2, 3])
  })
})

describe('assignState', () => {
  const device = (groupId: number, group_pending = false) => ({ groupId, group_pending }) as Device

  it('is confirmed only when the device has said so', () => {
    expect(assignState(device(5), 5, true)).toBe('confirmed')
    expect(assignState(device(5, true), 5, true)).toBe('waiting')
    expect(assignState(device(5, true), 5, false)).toBe('not_confirmed')
    expect(assignState(undefined, 5, false)).toBe('not_confirmed')
  })

  it('notices when the group has changed since', () => {
    expect(assignState(device(7), 5, true)).toBe('waiting')
    expect(assignState(device(7), 5, false)).toBe('moved')
  })

  it('names Unconfigured', () => {
    expect(assignText('confirmed', 0)).toBe('Set to Unconfigured')
  })
})
