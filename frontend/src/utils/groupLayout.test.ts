import { describe, expect, it } from 'vitest'

import {
  changeOf,
  closeGaps,
  devicesConcerned,
  groupsOfAction,
  markDeleted,
  numbersOf,
  readLayout,
  undelete,
  type LayoutBase,
} from './groupLayout'
import type { Group, SceneAction } from '@/api/types'

const group = (id: number): Group => ({
  id, name: `Group ${id}`, static: false, dev_type: 0, device_count: 0, caps_in_group: {},
})

/** Groups 1, 2, 4 and 5; 3 and 6 are free. */
const base: LayoutBase = { groups: [0, 1, 2, 4, 5].map(group), slots: 7, reserved: [] }

const ids = (rows: Array<{ group: Group | null }>) => rows.map((r) => r.group?.id ?? null)

describe('the draft of the group numbers', () => {
  it('starts with every number, free ones included, and nothing to apply', () => {
    const layout = readLayout(base)
    expect(ids(layout.rows)).toEqual([1, 2, null, 4, 5, null])
    expect(changeOf(layout, base)).toEqual({
      order: [null, 1, 2, null, 4, 5, null], delete: [], mapping: new Map(), dirty: false,
    })
  })

  it('leaves the number of a deleted group free', () => {
    const change = changeOf(markDeleted(readLayout(base), new Set([2])), base)
    expect(change.order).toEqual([null, 1, null, null, 4, 5, null])
    expect(change.delete).toEqual([2])
    expect([...change.mapping]).toEqual([[2, 0]])
    expect(change.dirty).toBe(true)
  })

  it('gives a row that becomes a free number another key', () => {
    const before = readLayout(base)
    const marked = markDeleted(before, new Set([2]))
    expect(marked.rows[1]!.key).not.toBe(before.rows[1]!.key)
    expect(undelete(marked, 2)).toEqual(before)
  })

  it('closes all gaps, also those of deleted groups', () => {
    const change = changeOf(closeGaps(markDeleted(readLayout(base), new Set([2]))), base)
    expect(change.order).toEqual([null, 1, 4, 5])
    expect(change.delete).toEqual([2])
    expect([...change.mapping].sort()).toEqual([[2, 0], [4, 2], [5, 3]])
  })

  it('closes a single gap', () => {
    const layout = closeGaps(readLayout(base), 'gap-3')
    expect(ids(layout.rows)).toEqual([1, 2, 4, 5, null])
  })

  it('counts a gap at the end as a change, although no group moves', () => {
    const change = changeOf(closeGaps(readLayout(base), 'gap-6'), base)
    expect(change.mapping.size).toBe(0)
    expect(change.dirty).toBe(true)
  })

  it('takes a deletion back', () => {
    const marked = markDeleted(readLayout(base), new Set([2, 4]))
    expect(ids(undelete(marked, 2).rows)).toEqual([1, 2, null, null, 5, null])
    expect(changeOf(undelete(undelete(marked, 2), 4), base).dirty).toBe(false)
    // Its number is closed by now, so it goes to the end.
    const later = undelete(closeGaps(marked), 4)
    expect(ids(later.rows)).toEqual([1, 5, 4])
    expect(changeOf(later, base).delete).toEqual([2])
  })

  it('leaves out reserved numbers', () => {
    const reserved: LayoutBase = { groups: [0, 1, 2, 4, 5].map(group), slots: 7, reserved: [3] }
    const layout = readLayout(reserved)
    expect(ids(layout.rows)).toEqual([1, 2, 4, 5, null])
    expect(numbersOf(layout.rows, [3])).toEqual([1, 2, 4, 5, 6])
    expect(changeOf(layout, reserved).dirty).toBe(false)
    const change = changeOf(closeGaps(markDeleted(layout, new Set([1, 4, 5]))), reserved)
    expect(change.order).toEqual([null, 2, null, null])
  })

  it('counts the devices to be told', () => {
    const devices = [
      { groupId: 1, online: true }, { groupId: 4, online: true },
      { groupId: 4, online: false }, { groupId: 2, online: false },
    ]
    expect(devicesConcerned(devices, new Map([[4, 3], [2, 0]]))).toEqual({ total: 3, offline: 2 })
  })
})

describe('groupsOfAction', () => {
  it('finds every place that names a group', () => {
    const action = {
      kind: 'offset_group',
      target: { kind: 'groups', value: [1, 2] },
      offset: { mode: 'explicit', values: [{ id: 3, offset_ms: 0 }] },
      actions: [{ kind: 'rl_preset', target: { kind: 'groups', value: [4] } }],
    } as unknown as SceneAction
    expect([...groupsOfAction(action)].sort()).toEqual([1, 2, 3, 4])
    const fade = { kind: 'fade', target: { kind: 'except', value: [7] } } as unknown as SceneAction
    expect([...groupsOfAction(fade)]).toEqual([7])
    const node = { kind: 'rl_preset', target: { kind: 'device', value: 'AABB' } } as unknown as SceneAction
    expect([...groupsOfAction(node)]).toEqual([])
  })
})
