/** What the page says about the firmware release of a node or a gateway. Whether
 *  it fits the host is decided there (``racelink/domain/release.py``). */

import type { ReleaseState } from '@/api/types'

export function releaseText(version?: string | null, state?: ReleaseState | null): string {
  if (state === 'older') return version ? `${version}, older` : 'before 1.0'
  if (state === 'newer') return `${version}, newer`
  return version || '—'
}

/** Whether host and firmware are made for each other. Not reported yet is no fault. */
export function releaseFits(state?: ReleaseState | null): boolean {
  return state !== 'older' && state !== 'newer'
}

export function releaseHint(state?: ReleaseState | null): string {
  switch (state) {
    case 'older':
      return 'This firmware is made for an older host. Some functions may not work until it is updated.'
    case 'newer':
      return 'This firmware is made for a newer host. Update the host, with RotorHazard the RaceLink plugin.'
    case 'ok':
      return 'This firmware fits the host.'
    default:
      return 'The firmware release has not been reported yet.'
  }
}
