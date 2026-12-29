import { ref } from 'vue'

import { apiPost } from '@/api/client'
import { useToast } from '@/composables/useToast'

/** Make a device flash so that it can be found. The device does not confirm
 *  it: "sent" is all the host can say.
 *
 *  The endpoint and the opcode are called "indicate", what the operator does
 *  is "Locate"; "identify" is reserved for the search for devices. */
export function useLocate() {
  const toast = useToast()
  /** Devices whose request is on its way. A second click does not pile up. */
  const locating = ref<Set<string>>(new Set())

  async function locate(addr: string, name: string) {
    if (locating.value.has(addr)) return
    locating.value.add(addr)
    try {
      const r = await apiPost('/api/devices/indicate', { macs: [addr] })
      if (r.ok && r.count) {
        toast.show(`Locate sent to ${name || addr}.`)
        return
      }
      const failed = r.failed as Array<{ error: string }> | undefined
      toast.error(`${name || addr} not located: ${r.error || failed?.[0]?.error || 'nothing was sent'}`)
    } finally {
      locating.value.delete(addr)
    }
  }

  return { locating, locate }
}
