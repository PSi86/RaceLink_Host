import type { SceneRunResult } from '@/api/types'

/** What the page says after a run. A step that left out a network or a device is incomplete, not failed. */
export function runMessage(result: SceneRunResult | null): { failed: boolean; text: string } {
  if (result?.error) return { failed: true, text: `Run finished with errors: ${result.error}` }
  const steps = result?.actions ?? []
  const why = (step: { index: number; error?: string }) => (step.error ? ` Step ${step.index + 1}: ${step.error}` : '')
  const failed = steps.filter((step) => step.state === 'error')
  const last = failed.at(-1)
  if (last && steps.some((step) => step.state === 'skipped')) {
    return { failed: true, text: `Run stopped at step ${last.index + 1}${last.error ? `: ${last.error}` : '.'}` }
  }
  if (failed.length > 0) {
    return { failed: true, text: `Run finished with ${failed.length} action error${failed.length === 1 ? '' : 's'}.${why(failed[0]!)}` }
  }
  const incomplete = steps.filter((step) => step.state === 'degraded')
  if (incomplete.length > 0) {
    return { failed: false, text: `Run finished, ${incomplete.length} step${incomplete.length === 1 ? '' : 's'} incomplete.${why(incomplete[0]!)}` }
  }
  return { failed: false, text: `Run complete in ${Math.round(Number(result?.total_duration_ms ?? 0))} ms.` }
}
