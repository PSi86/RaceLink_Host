import { until } from '@vueuse/core'

import type { TaskSnapshot } from '@/api/types'
import { useGatewayStore } from '@/stores/gateway'

/** Wait for a task. Returns null when another one has taken its place, or the
 *  host has restarted. ``before`` is the id of the task before it: the page may
 *  still have that one when the answer to the request is there. */
export async function taskEnd(started: TaskSnapshot, before: number | undefined): Promise<TaskSnapshot | null> {
  const gateway = useGatewayStore()
  let seen = false
  const task = await until(() => gateway.task).toMatch((t) => {
    if (t.id !== started.id) return seen || t.id !== before
    seen = true
    return t.state !== 'running'
  })
  return task.id === started.id ? (task as TaskSnapshot) : null
}
