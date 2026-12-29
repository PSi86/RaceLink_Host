/** What the page says about the devices that have answered a search, and which
 *  groups they can be put in. The facts come from the host
 *  (``racelink/services/search_result.py``), this only words them. */

import type { Device, FoundDevice, Group } from '@/api/types'

export function outcomeText(d: FoundDevice): string {
  const text = whatHappened(d)
  if (d.known) return text
  return text ? `New device. ${text}` : 'New device'
}

function whatHappened(d: FoundDevice): string {
  switch (d.outcome) {
    case 'unchanged':
      return 'Unchanged'
    case 'joined':
      return d.group === 0 ? '' : 'Listed in the group it is in'
    case 'set':
      if (d.group === 0) return `Taken out of group ${d.reported}, which is not its group here`
      if (d.reported === 0 && d.group_before === d.group) return 'Had no group, got its group back'
      return `Moved to group ${d.group}`
    case 'not_confirmed':
      return `Has not confirmed group ${d.group}. It is sent again when the device answers`
    case 'not_sent':
      return `Group ${d.group} was not sent yet. It is sent when the device answers next`
    case 'no_such_group':
      return `Group ${d.reported} does not exist here, left as it is`
  }
}

/** Devices without a group are the ones a search is usually made for. */
export function needsGroup(d: FoundDevice): boolean {
  return d.reported === 0 && d.group === 0
}

/** The networks of these devices. More than one: they cannot share a group. */
export function networksOf(devices: Array<{ network_id?: string | null }>): string[] {
  return [...new Set(devices.map((d) => d.network_id).filter((id): id is string => !!id))]
}

/** A group belongs to the network of its members, an empty one to none. */
export function groupFits(group: Pick<Group, 'id' | 'network_id'>, networks: string[]): boolean {
  if (group.id === 0) return true
  if (networks.length > 1) return false
  return !group.network_id || networks.length === 0 || networks[0] === group.network_id
}

export type AssignState = 'confirmed' | 'waiting' | 'not_confirmed' | 'moved'

/** Whether the device is in the group it was assigned to, as the host knows it
 *  now. ``running``: the host is still sending the groups. */
export function assignState(device: Device | undefined, target: number, running: boolean): AssignState {
  if (device && Number(device.groupId) === target && !device.group_pending) return 'confirmed'
  if (running) return 'waiting'
  if (device && Number(device.groupId) !== target) return 'moved'
  return 'not_confirmed'
}

export function assignText(state: AssignState, target: number): string {
  switch (state) {
    case 'confirmed':
      return target === 0 ? 'Set to Unconfigured' : `Assigned to group ${target}`
    case 'waiting':
      return `Sending group ${target}…`
    case 'moved':
      return `Not in group ${target}`
    case 'not_confirmed':
      return `Has not confirmed group ${target}. It is sent again when the device answers`
  }
}
