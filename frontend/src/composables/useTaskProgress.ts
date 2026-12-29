import { computed } from 'vue'

import { useDevicesStore } from '@/stores/devices'
import { useGatewayStore } from '@/stores/gateway'
import { taskProgress } from '@/utils/taskProgress'

/** The step the running task is at, with the names of the devices. */
export function useTaskProgress() {
  const gateway = useGatewayStore()
  const devices = useDevicesStore()

  const nameOf = (mac: string) => {
    const dev = devices.devices.find((d) => d.addr?.toUpperCase() === mac.toUpperCase())
    return dev?.name || mac
  }
  return computed(() => taskProgress(gateway.task, nameOf))
}
