import type { TaskWait } from '@/api/types'

const seconds = (s: number) => `${Number(s.toFixed(1))} s`

/** What the host waits for on one gateway, in words. */
export function waitText(w: TaskWait): string {
  if (w.kind === 'restart') return w.window_s === null ? 'Restarting' : `Restarting, gets ${seconds(w.window_s)}`
  if (w.kind === 'reply') {
    if (w.window_s === null) return 'Sending…'
    if (w.rounds === 1) return 'Waiting for the answer'
    return `${w.round === 1 ? 'Waiting for the answer' : 'No answer yet'}, attempt ${w.round} of ${w.rounds}`
  }
  const answered = w.expected ? `${w.answered} of ${w.expected} answered` : `${w.answered} answered`
  if (w.done) return w.answered || w.expected ? answered : 'No answer'
  if (w.round > 1) return `${answered}, asking ${w.kind === 'status' ? 'the others ' : ''}again`
  if (w.answered === 0) {
    return w.window_s === null ? 'Asking…' : `No answer yet, waiting up to ${seconds(w.window_s)}`
  }
  return w.window_s === null ? `${answered}, asking again` : `${answered}, waiting for more`
}

/** CSS for the bar: it is ``remaining_s`` of ``window_s`` full when it appears
 *  and empty when the host stops waiting. ``null`` = nothing runs out. */
export function waitAnimation(w: TaskWait): { animationDuration: string; animationDelay: string } | null {
  if (w.window_s === null || w.remaining_s === null || w.window_s <= 0) return null
  const gone = Math.max(0, w.window_s - w.remaining_s)
  return { animationDuration: `${w.window_s.toFixed(3)}s`, animationDelay: `${(-gone).toFixed(3)}s` }
}

/** Of several gateways, the one the task will wait for longest. */
export function longestWait(waits: TaskWait[]): TaskWait | undefined {
  return waits.filter((w) => !w.done).sort((a, b) => (b.remaining_s ?? Infinity) - (a.remaining_s ?? Infinity))[0]
}
