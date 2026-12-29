<script setup lang="ts">
import { computed, ref, watch } from 'vue'

import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Button } from '@/components/ui/button'
import TaskProgress from '@/components/TaskProgress.vue'
import { apiPost } from '@/api/client'
import { useGatewayStore } from '@/stores/gateway'
import { useToast } from '@/composables/useToast'

const props = defineProps<{ open: boolean }>()
const emit = defineEmits<{ (e: 'update:open', value: boolean): void }>()

const gateway = useGatewayStore()
const toast = useToast()

// 2026-04-29 contract (legacy racelink.js, Re-sync handler): the
// ``skipOffline`` toggle defaults to false so the operator's no-click
// path is "push SET_GROUP to every device including offline ones" —
// matches the "Re-sync ALL" mental model. Reset every time the dialog
// opens so the previous run's choice doesn't silently persist.
const skipOffline = ref(false)
const submitting = ref(false)

const startDisabled = computed(() => submitting.value || gateway.busy)

watch(
  () => props.open,
  (next) => {
    if (!next) return
    skipOffline.value = false
  },
)

function close() {
  emit('update:open', false)
}

async function onSubmit(ev: Event) {
  ev.preventDefault()
  submitting.value = true
  try {
    const r = await apiPost('/api/groups/force', { skipOffline: skipOffline.value })
    if (r?.busy && (!r.task || (r.task as { name?: string }).name !== 'force_groups')) {
      toast.error('Another task is running — try again shortly.')
      return
    }
    if (!r?.ok) {
      toast.error(`Re-sync failed: ${r?.error || 'unknown error'}`)
      return
    }
    toast.show(
      skipOffline.value
        ? 'Re-syncing group config (skipping offline)…'
        : 'Re-syncing group config…',
    )
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <Dialog :open="open" @update:open="(v) => emit('update:open', v)">
    <DialogContent>
      <DialogHeader>
        <DialogTitle>Re-sync group config</DialogTitle>
        <DialogDescription>
          Re-broadcasts every device's stored groupId to the network so the radio state matches the host's view.
          Online devices ACK in ~300&nbsp;ms; offline devices time out at ~4.7&nbsp;s per node unless skipped.
        </DialogDescription>
      </DialogHeader>

      <form class="grid gap-4" @submit="onSubmit">
        <label class="flex items-center gap-2 text-sm">
          <input type="checkbox" v-model="skipOffline" class="h-4 w-4 accent-primary" />
          <span>Skip offline devices</span>
        </label>
        <p class="text-xs text-muted-foreground">
          A skipped device gets its group on its own when it is switched on or when a gateway is connected. A device whose
          group was changed while it was out of reach gets it when it answers the next status query. Leave unchecked to
          push to every known device now.
        </p>

        <TaskProgress :names="['force_groups']" />

        <DialogFooter>
          <Button type="button" variant="secondary" @click="close">Close</Button>
          <Button variant="run" type="submit" :disabled="startDisabled">
            {{ submitting ? 'Starting…' : 'Re-sync' }}
          </Button>
        </DialogFooter>
      </form>
    </DialogContent>
  </Dialog>
</template>
