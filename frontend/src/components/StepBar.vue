<script setup lang="ts">
/** Fills with every finished step. The step that runs is not finished. */
import { computed } from 'vue'

const props = defineProps<{ step: number; steps: number }>()

const finished = computed(() => Math.min(1, Math.max(0, props.step - 1) / props.steps))
</script>

<template>
  <div
    class="h-1.5 overflow-hidden rounded-full border border-border bg-card/40"
    role="progressbar"
    aria-valuemin="0"
    :aria-valuemax="steps"
    :aria-valuenow="Math.max(0, step - 1)"
  >
    <div data-bar class="h-full bg-primary transition-[width]" :style="{ width: `${(finished * 100).toFixed(1)}%` }" />
  </div>
</template>
