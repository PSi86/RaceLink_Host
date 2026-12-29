<script setup lang="ts">
// Target picker for scene actions and offset_group containers.
// Three kinds:
//   * broadcast — every device (wire: recv3=FFFFFF, groupId=255)
//   * groups    — one or more groups (multi-group dialog opens here)
//   * device    — single MAC, picked from the devices store
//   * except    — all groups but these (global fade only)
//
// Emits the canonical SceneTarget shape consumed by the scenes_service
// validator. Multi-group is preserved on read-back (the picker shows
// the first id and a "+N more" hint).
//
// Allowed kinds + display labels come from
// ``useScenesStore().schema.target_kinds`` (or
// ``container_target_kinds`` when ``containerScope`` is true). The
// container variant excludes ``device`` because the offset formula is
// per-group.

import { computed, ref } from 'vue'

import { Button } from '@/components/ui/button'
import { RlSelectInput } from '@/components/forms'
import MultiGroupPickerDialog from './MultiGroupPickerDialog.vue'
import { useGroupsStore } from '@/stores/groups'
import { useDevicesStore } from '@/stores/devices'
import { useScenesStore } from '@/stores/scenes'
import type { SceneTarget, SceneTargetKind, SceneTargetKindOption } from '@/api/types'

const props = defineProps<{
  modelValue: SceneTarget | undefined
  /** When ``true``, exclude ``device`` (offset_group containers can't
   *  pin to a single device — the formula is per-group). */
  containerScope?: boolean
  /** Scene's explicit network scope (the editor passes this when the
   * scene's ``network_scope.mode === 'explicit'``). Restricts the
   * group / device dropdowns to entries whose ``network_id`` is in
   * this list. ``null`` / ``undefined`` (auto mode) → no extra
   * filter, status-quo behaviour. */
  scopeNetworkIds?: string[] | null
  /** Kinds of this action if they are its own (global fade). Its groups
   *  may then be in several networks, and an empty list stays empty
   *  instead of turning into a broadcast: "only these" with no group
   *  must not become "all". The server refuses to save it. */
  kinds?: SceneTargetKindOption[]
}>()

const emit = defineEmits<{ (e: 'update:modelValue', v: SceneTarget): void }>()

const groups = useGroupsStore()
const devices = useDevicesStore()
const scenes = useScenesStore()

const target = computed<SceneTarget>(() => {
  const v = props.modelValue
  if (v && allowedKinds.value.some((k) => k.value === v.kind)) return v
  return { kind: 'broadcast' }
})

// Fallback used until the editor schema lands; mirrors the host's
// ``target_kind_labels`` so a freshly-mounted picker still renders if
// the schema is still loading.
const FALLBACK_TARGET_KINDS: SceneTargetKindOption[] = [
  { value: 'broadcast', label: 'Broadcast' },
  { value: 'groups', label: 'Group' },
  { value: 'device', label: 'Device' },
]

const allowedKinds = computed<SceneTargetKindOption[]>(() => {
  if (props.kinds) return props.kinds
  const fromSchema = props.containerScope
    ? scenes.schema?.container_target_kinds
    : scenes.schema?.target_kinds
  if (Array.isArray(fromSchema) && fromSchema.length > 0) return fromSchema
  return props.containerScope
    ? FALLBACK_TARGET_KINDS.filter((k) => k.value !== 'device')
    : FALLBACK_TARGET_KINDS
})

/** Filter helper: when scope is set, restrict to in-scope networks.
 * Group id 0 (Unconfigured) is always visible — it's the
 * cross-network sink, same exception the server's boundary validator
 * makes. Devices/groups without a ``network_id`` (legacy data) pass
 * through unfiltered so legacy scenes don't disappear from the
 * dropdown when the operator switches to explicit mode. */
const groupOptions = computed(() => {
  const scope = props.scopeNetworkIds
  const eligible = scope == null
    ? groups.selectableGroups
    : groups.selectableGroups.filter((g) => {
        if (g.id === 0) return true
        const nid = g.network_id ?? null
        if (!nid) return true
        return scope.includes(nid)
      })
  return eligible.map((g) => ({ value: g.id, label: `${g.id}: ${g.name}` }))
})

const deviceOptions = computed(() => {
  const scope = props.scopeNetworkIds
  const eligible = scope == null
    ? devices.devices.filter((d) => Boolean(d.addr))
    : devices.devices
        .filter((d) => Boolean(d.addr))
        .filter((d) => {
          const nid = d.network_id ?? null
          if (!nid) return true
          return scope.includes(nid)
        })
  return eligible.map((d) => ({
    value: d.addr,
    label: d.name ? `${d.name} (${d.addr})` : d.addr,
  }))
})

/** One of the chosen groups was deleted. A new choice drops the note. */
const hasDeleted = computed(() => {
  const t = target.value
  return (t.kind === 'groups' || t.kind === 'except') && Boolean(t.deleted)
})

const currentGroupIds = computed<number[]>(() => {
  const t = target.value
  return (t.kind === 'groups' || t.kind === 'except') && Array.isArray(t.value)
    ? t.value.map((v) => Number(v)).filter((id) => id !== 0 || !hasDeleted.value)
    : []
})

const deletedNote = computed(() => {
  if (!hasDeleted.value) return ''
  if (target.value.kind === 'except') return 'A group chosen here was deleted.'
  return currentGroupIds.value.length > 0
    ? 'Another group chosen here was deleted.'
    : 'The group was deleted, this step sends nothing. Choose another group or remove the step.'
})

const groupValue = computed<number | null>(() => currentGroupIds.value[0] ?? null)

const groupExtraCount = computed(() => Math.max(0, currentGroupIds.value.length - 1))

const deviceValue = computed<string>(() => {
  const t = target.value
  return t.kind === 'device' ? String(t.value) : ''
})

function setKind(kind: SceneTargetKind) {
  if (kind === 'broadcast') {
    emit('update:modelValue', { kind: 'broadcast' })
    return
  }
  if (kind === 'groups' || kind === 'except') {
    const fallback = groupOptions.value[0]?.value
    const next: number[] = fallback !== undefined ? [Number(fallback)] : []
    // "Only these" and "all except these" are opposites. A list carried
    // over from one to the other would hit exactly the wrong groups.
    emit('update:modelValue', { kind, value: props.kinds ? [] : next })
    return
  }
  const fallbackDev = deviceOptions.value[0]?.value
  emit('update:modelValue', {
    kind: 'device',
    value: typeof fallbackDev === 'string' ? fallbackDev : '',
  })
}

function setGroupSingle(value: number | string) {
  const id = Number(value)
  if (!Number.isFinite(id)) return
  // Preserve any extra groups the saved scene had — the user is only
  // editing the first id via this picker; the multi-group dialog
  // (Slice 10c) lets them edit the rest.
  const tail = currentGroupIds.value.slice(1).filter((gid) => gid !== id)
  emit('update:modelValue', { kind: listKind.value, value: [id, ...tail] })
}

function setDevice(value: number | string) {
  emit('update:modelValue', { kind: 'device', value: String(value || '').toUpperCase() })
}

// ---- multi-group picker ------------------------------------------
const multiOpen = ref(false)

const listKind = computed(() => (target.value.kind === 'except' ? 'except' : 'groups'))

function setGroupList(ids: number[]) {
  // Nothing chosen in place of a deleted group: that must not become "all".
  if (ids.length === 0 && hasDeleted.value) return
  if (ids.length === 0 && !props.kinds) {
    // Empty list isn't a valid groups target — degrade to broadcast
    // rather than emit an invalid shape the canonical validator
    // would reject at save time.
    emit('update:modelValue', { kind: 'broadcast' })
    return
  }
  emit('update:modelValue', { kind: listKind.value, value: ids })
}
</script>

<template>
  <div class="flex flex-col gap-2">
    <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm">
      <label
        v-for="opt in allowedKinds"
        :key="opt.value"
        class="inline-flex items-center gap-1.5"
      >
        <input
          type="radio"
          class="accent-primary"
          :checked="target.kind === opt.value"
          @change="setKind(opt.value)"
        />
        {{ opt.label }}
      </label>
    </div>

    <div
      v-if="target.kind === 'groups' || target.kind === 'except'"
      class="flex flex-wrap items-center gap-2"
    >
      <RlSelectInput
        :model-value="groupValue ?? ''"
        :options="groupOptions"
        :placeholder="groupOptions.length > 0 ? 'Choose a group…' : 'No groups available'"
        @update:model-value="setGroupSingle"
      />
      <span v-if="groupExtraCount > 0" class="text-xs text-muted-foreground">
        + {{ groupExtraCount }} more group{{ groupExtraCount === 1 ? '' : 's' }}
      </span>
      <Button type="button" size="sm" variant="ghost" @click="multiOpen = true">
        {{ groupExtraCount > 0 ? 'Edit list…' : 'Pick multiple…' }}
      </Button>
      <p v-if="deletedNote" class="w-full text-xs text-warn">{{ deletedNote }}</p>
    </div>

    <div v-else-if="target.kind === 'device'" class="flex flex-wrap items-center gap-2">
      <RlSelectInput
        :model-value="deviceValue"
        :options="deviceOptions"
        :placeholder="'No devices known'"
        @update:model-value="setDevice"
      />
    </div>

    <MultiGroupPickerDialog
      v-model:open="multiOpen"
      :model-value="currentGroupIds"
      :scope-network-ids="scopeNetworkIds"
      :any-network="Boolean(kinds)"
      @update:model-value="setGroupList"
    />
  </div>
</template>
