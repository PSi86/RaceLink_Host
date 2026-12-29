import type { TaskWait } from '@/api/types'

/** What a search is doing on one gateway, in words. */
export function waitText(w: TaskWait): string {
  const answered = `${w.answered} answered`
  if (w.done) return w.answered ? answered : 'No answer'
  if (w.answered === 0) {
    return w.window_s === null ? 'Asking…' : `No answer yet, waiting up to ${Number(w.window_s.toFixed(1))} s`
  }
  return w.round > 1 || w.window_s === null ? `${answered}, asking again` : `${answered}, waiting for more`
}

/** CSS for the bar: it is ``remaining_s`` of ``window_s`` full when it appears
 *  and empty when the host stops waiting. ``null`` = nothing runs out. */
export function waitAnimation(w: TaskWait): { animationDuration: string; animationDelay: string } | null {
  if (w.window_s === null || w.remaining_s === null || w.window_s <= 0) return null
  const gone = Math.max(0, w.window_s - w.remaining_s)
  return { animationDuration: `${w.window_s.toFixed(3)}s`, animationDelay: `${(-gone).toFixed(3)}s` }
}
