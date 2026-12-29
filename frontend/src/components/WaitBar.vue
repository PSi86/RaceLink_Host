<script setup lang="ts">
/**
 * Empties while the host waits, and is full again after every report.
 *
 * The times come from the host. An empty bar means that its time is up; that
 * it is over is shown only when the host says so (``wait.done``).
 */
import { computed } from 'vue'

import type { TaskWait } from '@/api/types'
import { waitAnimation } from '@/utils/taskWait'

const props = defineProps<{ wait: TaskWait }>()

const animation = computed(() => waitAnimation(props.wait))
/** A running CSS animation does not take over new times, so every report gets
 *  a bar of its own. */
const barKey = computed(() => `${props.wait.round}/${props.wait.answered}/${props.wait.remaining_s}`)
</script>

<template>
  <div class="h-1.5 overflow-hidden rounded-full border border-border bg-card/40">
    <div
      v-if="!wait.done"
      :key="barKey"
      data-bar
      :class="['wait-bar h-full bg-primary', { running: animation }]"
      :style="animation ?? undefined"
    />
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
