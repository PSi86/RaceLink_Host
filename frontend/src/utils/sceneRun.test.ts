import { createPinia, setActivePinia } from 'pinia'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { SceneRunResult } from '@/api/types'
import { useScenesStore } from '@/stores/scenes'
import { runMessage } from './sceneRun'

const NOT_SENT = 'not sent in network Start (no gateway connected)'
const run = (...states: [string, string?][]): SceneRunResult => ({
  ok: states.every(([state]) => state === 'ok'),
  total_duration_ms: 153,
  actions: states.map(([state, error], index) => ({ index, state, ...(error ? { error } : {}) })),
})

describe('runMessage', () => {
  it('names the time of a complete run', () => {
    expect(runMessage(run(['ok'], ['ok']))).toEqual({ failed: false, text: 'Run complete in 153 ms.' })
  })
  it('does not call a run failed that only left out a network', () => {
    expect(runMessage(run(['ok'], ['degraded', NOT_SENT], ['ok']))).toEqual({
      failed: false, text: `Run finished, 1 step incomplete. Step 2: ${NOT_SENT}`,
    })
    expect(runMessage(run(['degraded', NOT_SENT], ['degraded', NOT_SENT])).text).toBe(
      `Run finished, 2 steps incomplete. Step 1: ${NOT_SENT}`,
    )
  })
  it('says at which step a run stopped', () => {
    expect(runMessage(run(['degraded', NOT_SENT], ['error', 'send failed'], ['skipped', 'skipped: aborted']))).toEqual({
      failed: true, text: 'Run stopped at step 2: send failed',
    })
  })
  it('counts the errors of a run that went on', () => {
    expect(runMessage(run(['error', 'send failed'], ['ok'], ['error', 'other']))).toEqual({
      failed: true, text: 'Run finished with 2 action errors. Step 1: send failed',
    })
  })
})

describe('runDraft', () => {
  afterEach(() => vi.unstubAllGlobals())
  const answer = (status: number, body: unknown) =>
    vi.stubGlobal('fetch', async () => new Response(JSON.stringify(body), { status }))
  const store = () => {
    setActivePinia(createPinia())
    const scenes = useScenesStore()
    scenes.draft = { key: 's', label: 's', actions: [{ kind: 'sync' }], stop_on_error: true } as typeof scenes.draft
    return scenes
  }

  it('keeps the result of a run with an incomplete step', async () => {
    const scenes = store()
    const result = run(['degraded', NOT_SENT])
    answer(200, { ok: false, result })
    expect(await scenes.runDraft()).toEqual({ ok: true })
    expect(scenes.lastRunResult).toEqual(result)
  })
  it('passes on why a run did not start', async () => {
    const scenes = store()
    answer(200, { ok: false, result: { ok: false, scene_key: 's', error: 'refused', actions: [] } })
    expect(await scenes.runDraft()).toEqual({ ok: false, error: 'refused' })
    answer(409, { ok: false, error: 'busy' })
    expect(await scenes.runDraft()).toEqual({ ok: false, error: 'busy' })
    expect(scenes.lastRunResult).toBeNull()
  })
})
