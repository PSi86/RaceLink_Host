<script setup lang="ts">
/** One gateway of a running task: what the host waits for there, and for how
 *  long. */
import type { TaskWait } from '@/api/types'
import WaitBar from '@/components/WaitBar.vue'
import { waitText } from '@/utils/taskWait'

defineProps<{ name: string; wait: TaskWait }>()
</script>

<template>
  <div class="grid min-w-0 gap-1 text-sm">
    <div class="flex min-w-0 items-baseline justify-between gap-3">
      <span class="min-w-0 truncate font-medium">{{ name }}</span>
      <span class="shrink-0 text-muted-foreground">{{ waitText(wait) }}</span>
    </div>
    <WaitBar :wait="wait" />
  </div>
</template>
