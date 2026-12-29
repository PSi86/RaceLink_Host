<script setup lang="ts">
// "Keep dimming" of a colour step: with it, groups that a global fade has
// dimmed get the new colour in the dark. Without it, the colour ends the
// dimming. A plain yes or no of the step, there is no preset to inherit it
// from, so it is not one of the tri-state flag overrides.

import { computed } from 'vue'

import type { SceneAction } from '@/api/types'

// Mutates the action directly, like SceneFlagsOverride.
const props = defineProps<{ action: SceneAction }>()

const keeps = computed({
  get: () => props.action.flags_override?.keep_dimming === true,
  set: (on: boolean) => {
    const flags = { ...(props.action.flags_override ?? {}) }
    delete flags.keep_dimming
    if (on) flags.keep_dimming = true
    if (Object.keys(flags).length > 0) props.action.flags_override = flags
    else delete props.action.flags_override
  },
})
</script>

<template>
  <label
    class="inline-flex items-center gap-2 self-start text-xs text-muted-foreground"
    title="Groups dimmed by a Global Fade stay dimmed and get this colour in the dark. Without this, the colour ends the dimming."
  >
    <input v-model="keeps" type="checkbox" class="h-4 w-4 accent-primary" />
    <span>Keep dimming</span>
  </label>
</template>
