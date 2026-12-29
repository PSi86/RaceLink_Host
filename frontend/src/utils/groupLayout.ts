// The draft of the "Manage groups" dialog: which group gets which number.
//
// A group's number is its position in the list and what the nodes go by, so
// nothing here takes effect until the operator applies it. Everything is a
// plain function on plain data; the dialog only holds the result.

import type { Device, Group, SceneAction } from '@/api/types'

export interface LayoutRow {
  /** Differs between a group and the free number it leaves: the two look
   *  different, and Vue would reuse the element for the same key. */
  key: string
  /** The group that gets this number; ``null``: the number stays free. */
  group: Group | null
  /** On a free number: the group that has it now and is to be deleted. */
  deleting: Group | null
}

export interface Layout {
  rows: LayoutRow[]
  /** To be deleted, and their number has been closed. */
  closed: Group[]
}

/** What the draft started from. */
export interface LayoutBase {
  groups: Group[]
  /** One more than the highest number in use, gaps included. */
  slots: number
  /** Numbers that are not up for change, apart from 0. */
  reserved: number[]
}

export function readLayout(base: LayoutBase): Layout {
  const byId = new Map(base.groups.map((g) => [g.id, g]))
  const rows: LayoutRow[] = []
  for (let n = 1; n < base.slots; n += 1) {
    if (base.reserved.includes(n)) continue
    const group = byId.get(n) ?? null
    rows.push({ key: group ? `group-${n}` : `gap-${n}`, group, deleting: null })
  }
  return { rows, closed: [] }
}

/** The number of each row: counted from 1, reserved numbers left out. */
export function numbersOf(rows: LayoutRow[], reserved: number[]): number[] {
  const out: number[] = []
  let n = 0
  for (let i = 0; i < rows.length; i += 1) {
    do n += 1
    while (reserved.includes(n))
    out.push(n)
  }
  return out
}

export function markDeleted(layout: Layout, ids: ReadonlySet<number>): Layout {
  return {
    ...layout,
    rows: layout.rows.map((row) =>
      row.group && ids.has(row.group.id)
        ? { key: `deleting-${row.group.id}`, group: null, deleting: row.group }
        : row,
    ),
  }
}

/** Keep a group after all: in its place, or at the end if that is closed. */
export function undelete(layout: Layout, id: number): Layout {
  const closed = layout.closed.find((g) => g.id === id)
  const rows = layout.rows.map((row) =>
    row.deleting?.id === id ? { key: `group-${id}`, group: row.deleting, deleting: null } : row,
  )
  if (closed) rows.push({ key: `group-${id}`, group: closed, deleting: null })
  return { rows, closed: layout.closed.filter((g) => g.id !== id) }
}

/** Close one free number, or all of them. The groups behind it move up. */
export function closeGaps(layout: Layout, key?: string): Layout {
  const closing = (row: LayoutRow) => row.group === null && (key === undefined || row.key === key)
  return {
    rows: layout.rows.filter((row) => !closing(row)),
    closed: [
      ...layout.closed,
      ...layout.rows.filter(closing).flatMap((row) => (row.deleting ? [row.deleting] : [])),
    ],
  }
}

export interface LayoutChange {
  /** For ``/api/groups/resort``: index = new number, value = present one. */
  order: Array<number | null>
  delete: number[]
  /** Present number → new number, only where it changes. Deleted: 0. */
  mapping: Map<number, number>
  /** False: applying would change nothing. */
  dirty: boolean
}

export function changeOf(layout: Layout, base: LayoutBase): LayoutChange {
  const numbers = numbersOf(layout.rows, base.reserved)
  const last = Math.max(0, ...numbers, ...base.reserved)
  // 0 and the reserved numbers may be left out, the server keeps them.
  const order: Array<number | null> = Array.from({ length: last + 1 }, () => null)
  const mapping = new Map<number, number>()
  const gone = layout.closed.map((g) => g.id)
  layout.rows.forEach((row, i) => {
    const number = numbers[i]!
    if (row.group) {
      order[number] = row.group.id
      if (row.group.id !== number) mapping.set(row.group.id, number)
    } else if (row.deleting) {
      gone.push(row.deleting.id)
    }
  })
  gone.sort((a, b) => a - b)
  for (const id of gone) mapping.set(id, 0)
  return { order, delete: gone, mapping, dirty: mapping.size > 0 || order.length !== base.slots }
}

/** Devices that need a message, and how many of them cannot be told now. */
export function devicesConcerned(
  devices: Array<Pick<Device, 'groupId' | 'online'>>,
  mapping: ReadonlyMap<number, number>,
): { total: number; offline: number } {
  const concerned = devices.filter((d) => mapping.has(Number(d.groupId)))
  return { total: concerned.length, offline: concerned.filter((d) => !d.online).length }
}

/** Every group number an action names, also inside an offset group. */
export function groupsOfAction(action: SceneAction): Set<number> {
  const out = new Set<number>()
  const target = action.target
  if (target && 'value' in target && Array.isArray(target.value)) {
    for (const id of target.value) out.add(Number(id))
  }
  for (const entry of action.offset?.values ?? []) out.add(Number(entry.id))
  for (const child of action.actions ?? []) {
    for (const id of groupsOfAction(child)) out.add(id)
  }
  return out
}
