import { computed } from 'vue'

import type { TaskWait } from '@/api/types'
import { useGatewayStore } from '@/stores/gateway'
import { useGatewaysStore } from '@/stores/gateways'

/** What the running task waits for on each gateway, with the name of its
 *  network, in a fixed order. */
export function useTaskWaits() {
  const gateway = useGatewayStore()
  const gateways = useGatewaysStore()

  const networkName = (ident: string) =>
    gateways.list.find((g) => g.ident_mac === ident)?.network_name || `Gateway ${ident.replace(/:/g, '').slice(-4)}`

  return computed<Array<{ name: string; wait: TaskWait }>>(() =>
    (gateway.task.waits ?? [])
      .map((wait) => ({ name: networkName(wait.gateway_id), wait }))
      .sort((a, b) => a.name.localeCompare(b.name)),
  )
}
