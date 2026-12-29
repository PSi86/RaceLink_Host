<script setup lang="ts">
/**
 * One of the tasks ``names`` in a dialog: its step while it runs, then what it
 * has achieved. A task that had already finished when the dialog was opened is
 * not shown.
 */
import { computed, ref, watch } from 'vue'

import StepBar from '@/components/StepBar.vue'
import WaitRow from '@/components/WaitRow.vue'
import { useTaskProgress } from '@/composables/useTaskProgress'
import { useTaskWaits } from '@/composables/useTaskWaits'
import { useGatewayStore } from '@/stores/gateway'
import { taskSummary, taskTitle } from '@/utils/taskProgress'

const props = defineProps<{ names: string[] }>()

const gateway = useGatewayStore()
const progress = useTaskProgress()
const waits = useTaskWaits()

const mine = computed(() => props.names.includes(gateway.task.name ?? ''))
const running = computed(() => (mine.value ? progress.value : null))
const seen = ref<number | null>(null)
watch(running, (now) => now && (seen.value = gateway.task.id ?? null), { immediate: true })

const outcome = computed(() => {
  const t = gateway.task
  if (!mine.value || t.state === 'running' || seen.value === null || t.id !== seen.value) return ''
  const what = t.state === 'error' ? `failed: ${t.last_error || 'unknown error'}` : taskSummary(t) || 'done'
  return `${taskTitle(t.name)}: ${what}`
})
</script>

<template>
  <!-- min-w-0: in the grid of a dialog a long text would push it wider. It
       wraps, because what matters may be at its end (attempt 2 of 3). -->
  <div v-if="running" class="grid min-w-0 gap-2 text-sm" role="status">
    <div class="flex min-w-0 items-baseline justify-between gap-3">
      <span class="min-w-0 [overflow-wrap:anywhere]">{{ running.title }}: {{ running.text }}</span>
      <span v-if="running.steps && running.step" class="shrink-0 tabular-nums text-muted-foreground">
        {{ running.step }} / {{ running.steps }}
      </span>
    </div>
    <StepBar v-if="running.steps" :step="running.step ?? 0" :steps="running.steps" />
    <template v-if="running.showWaits">
      <WaitRow v-for="w in waits" :key="w.wait.gateway_id" :name="w.name" :wait="w.wait" />
    </template>
  </div>
  <p v-else-if="outcome" class="m-0 min-w-0 text-sm text-muted-foreground [overflow-wrap:anywhere]" role="status">{{ outcome }}</p>
</template>
