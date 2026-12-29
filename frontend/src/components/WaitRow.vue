<script setup lang="ts">
/**
 * One gateway of a running search: how many devices have answered, and a bar
 * that empties while nobody answers and is full again after every answer.
 *
 * The times come from the host. An empty bar means that its time is up; that
 * the search is over is shown only when the host says so (``wait.done``).
 */
import { computed } from 'vue'

import type { TaskWait } from '@/api/types'
import { waitAnimation, waitText } from '@/utils/taskWait'

const props = defineProps<{ name: string; wait: TaskWait }>()

const animation = computed(() => waitAnimation(props.wait))
/** A running CSS animation does not take over new times, so every report gets
 *  a bar of its own. */
const barKey = computed(() => `${props.wait.round}/${props.wait.answered}/${props.wait.remaining_s}`)
</script>

<template>
  <div class="grid gap-1 text-sm">
    <div class="flex items-baseline justify-between gap-3">
      <span class="min-w-0 truncate font-medium">{{ name }}</span>
      <span class="shrink-0 text-muted-foreground">{{ waitText(wait) }}</span>
    </div>
    <div class="h-1.5 overflow-hidden rounded-full border border-border bg-card/40">
      <div
        v-if="!wait.done"
        :key="barKey"
        data-bar
        :class="['wait-bar h-full bg-primary', { running: animation }]"
        :style="animation ?? undefined"
      />
    </div>
  </div>
</template>

<style scoped>
.wait-bar {
  transform-origin: left;
}
.wait-bar.running {
  animation-name: wait-shrink;
  animation-timing-function: linear;
  animation-fill-mode: both;
}
@keyframes wait-shrink {
  from {
    transform: scaleX(1);
  }
  to {
    transform: scaleX(0);
  }
}
</style>
