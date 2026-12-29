<script setup lang="ts">
/** The host has stopped before a channel change because devices do not answer.
 *  Nothing has been changed so far, and the operator decides. */
import { computed } from 'vue'

import { Button } from '@/components/ui/button'
import { useDevicesStore } from '@/stores/devices'

const props = defineProps<{ macs: string[] }>()
defineEmits<{ (e: 'cancel' | 'again' | 'others'): void }>()

const devices = useDevicesStore()
const names = computed(() =>
  props.macs.map((mac) => devices.devices.find((d) => d.addr === mac)?.name || mac).join(', '))
</script>

<template>
  <div role="alert" class="grid gap-2 rounded-md border border-warn/60 p-3 text-sm">
    <p class="m-0 min-w-0 [overflow-wrap:anywhere]">
      <span class="font-medium">Not answering: {{ names }}.</span>
      The gateway and all devices still have the old settings. A device that is
      off now stays on the old channel, and a Channel Scan has to bring it back
      later.
    </p>
    <div class="flex flex-wrap justify-end gap-2">
      <Button type="button" size="sm" variant="ghost" @click="$emit('cancel')">Cancel</Button>
      <Button type="button" size="sm" variant="secondary" @click="$emit('again')">Ask again</Button>
      <Button type="button" size="sm" variant="destructive" @click="$emit('others')">Change the others</Button>
    </div>
  </div>
</template>
