<script setup lang="ts">
// Group management: numbers (reorder, delete, close gaps) and the network a
// group is in.
//
// The numbers are a draft (``utils/groupLayout.ts``). Nothing happens until
// "Apply" sends it to ``POST /api/groups/resort`` in one piece, so each device
// gets at most one message however much was changed. The server tells the
// devices in a task (``transfer_groups``) that is followed here like the move.
//
// Move action posts to ``POST /api/groups/migrate-network`` with the
// selected ids + chosen target + offline_mode. The default ``block``
// mode rejects with HTTP 400 + ``detail.code == 'offline_block'`` if
// any member device is offline; the dialog then exposes Skip /
// Force fallback buttons (which re-submit with offline_mode='skip'
// or 'force' respectively). Non-block runs (and the post-fallback
// runs) start a TaskManager job; the route returns ``{ok, task}``
// immediately and the actual migration ticks live on the SSE
// ``task`` channel — surfaced here via ``gateway.task``. The
// dialog watches that snapshot to render live progress, disable
// controls, and refresh the in-dialog badges from the store when
// the task lands.
//
// Badges read the current network id via ``currentNetworkOf``
// (live store lookup) rather than the cached ``element.network_id``
// of the draggable item, so the per-row badge updates the moment
// SSE refreshes ``groups.groups`` after a successful migration —
// no dialog close/reopen needed.
//
// Moving to another network works on the groups as they are, so it is
// disabled while the draft has changes.

import { computed, nextTick, ref, watch } from 'vue'
import draggable from 'vuedraggable'
import { GripVertical, Loader2, Lock, Trash2, Undo2, X } from 'lucide-vue-next'

import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Button } from '@/components/ui/button'
import { useGroupsStore } from '@/stores/groups'
import { useDevicesStore } from '@/stores/devices'
import { useScenesStore } from '@/stores/scenes'
import { useNetworksStore } from '@/stores/networks'
import { useGatewayStore } from '@/stores/gateway'
import { useBeforeUnloadGuard } from '@/composables/useBeforeUnloadGuard'
import { useConfirm } from '@/composables/useConfirm'
import { useToast } from '@/composables/useToast'
import {
  changeOf,
  closeGaps,
  devicesConcerned,
  groupsOfAction,
  markDeleted,
  numbersOf,
  readLayout,
  undelete,
  type Layout,
  type LayoutBase,
  type LayoutRow,
} from '@/utils/groupLayout'
import type { Group, Scene } from '@/api/types'

const props = defineProps<{ open: boolean }>()
const emit = defineEmits<{ (e: 'update:open', value: boolean): void }>()

const groups = useGroupsStore()
const devices = useDevicesStore()
const scenes = useScenesStore()
const networks = useNetworksStore()
const gateway = useGatewayStore()
const toast = useToast()
const confirm = useConfirm()

const lockedGroups = computed<Group[]>(() =>
  groups.groups.filter((g) => g.id === 0 || g.static),
)

// === Numbers: the draft ===
const base = ref<LayoutBase>({ groups: [], slots: 1, reserved: [] })
const baseRevision = ref<string | undefined>(undefined)
const layout = ref<Layout>({ rows: [], closed: [] })
const carryReferences = ref(true)
const applying = ref(false)
const showPreview = ref(false)

const change = computed(() => changeOf(layout.value, base.value))
const isDirty = computed(() => change.value.dirty)
const numbers = computed(() => numbersOf(layout.value.rows, base.value.reserved))
const gapCount = computed(() => layout.value.rows.filter((row) => row.group === null).length)
const deleting = computed(() => new Set(change.value.delete))
const concerned = computed(() => devicesConcerned(devices.devices, change.value.mapping))
const renumbered = computed(() => change.value.mapping.size - change.value.delete.length)
/** The groups are no longer what the draft was started from. */
const outdated = computed(() => isDirty.value && !applying.value && groups.revision !== baseRevision.value)

/** Devices that do not know their group yet, from earlier changes. */
const unconfirmed = computed(() => devices.devices.filter((d) => d.group_pending))

function startDraft() {
  base.value = {
    groups: groups.groups.slice(),
    slots: groups.slots,
    reserved: groups.reserved.slice(),
  }
  baseRevision.value = groups.revision
  layout.value = readLayout(base.value)
  const ids = new Set(groups.groups.map((g) => g.id))
  selectedIds.value = new Set([...selectedIds.value].filter((id) => ids.has(id)))
}

// Follow changes made elsewhere as long as there is nothing to lose.
watch(
  () => groups.groups,
  () => {
    if (props.open && !isDirty.value && !applying.value) startDraft()
  },
)

function onDragged(rows: LayoutRow[]) {
  layout.value = { ...layout.value, rows }
}

function onDelete(ids: Set<number>) {
  layout.value = markDeleted(layout.value, ids)
  selectedIds.value = new Set([...selectedIds.value].filter((id) => !ids.has(id)))
}

function onKeep(id: number) {
  layout.value = undelete(layout.value, id)
}

function onCloseGaps(key?: string) {
  layout.value = closeGaps(layout.value, key)
}

function deviceCount(gid: number): number {
  return devices.devices.filter((d) => Number(d.groupId) === gid).length
}

// === Move state ===// === Move state ===
const selectedIds = ref<Set<number>>(new Set())
const targetNetworkId = ref<string>('')
const offlineMode = ref<'block' | 'skip' | 'force'>('block')
// ``moveSubmitting`` covers the brief window between clicking Move
// and the POST returning the task handle. Once the task is running
// the disable-gating switches to ``migrationRunning`` (live SSE).
const moveSubmitting = ref(false)
// Set to the offline_macs list returned by the server on a block
// rejection; null while idle. Drives the Skip / Force fallback UI.
const offlineBlock = ref<string[] | null>(null)

// Tracks an in-flight move started FROM this dialog so the
// task-state watcher can fire the right toast (count + target
// network label) and reset local state on completion. ``null``
// when no move is in flight or when the running task was started
// from somewhere else (e.g. another tab).
interface PendingMove {
  count: number
  targetLabel: string
}
const pendingMove = ref<PendingMove | null>(null)

// === Migration task (live SSE-driven) ===
// ``gateway.task`` is the global TaskManager snapshot kept in sync
// by the SSE handler. We only care about it while it carries OUR
// task name; everything else (firmware, presets, …) is ignored.
const migrationTask = computed(() => {
  if (gateway.task?.name === 'migrate_groups_to_network') return gateway.task
  return null
})
const migrationRunning = computed(() => migrationTask.value?.state === 'running')
// ``meta`` is replaced wholesale by each ``_progress`` payload on
// the server, so post-start fields like ``message`` aren't present
// in subsequent ticks. We fall back to a generic stage label when
// the explicit message has rolled over.
const migrationStage = computed<string>(
  () => String(migrationTask.value?.meta?.stage ?? ''),
)
const migrationMessage = computed<string>(
  () => String(migrationTask.value?.meta?.message ?? ''),
)
const migrationIndex = computed<number>(
  () => Number(migrationTask.value?.meta?.index ?? 0),
)
const migrationTotal = computed<number>(
  () => Number(migrationTask.value?.meta?.total ?? 0),
)
// Operator-facing one-liner combining message / stage / counter.
const migrationLabel = computed<string>(() => {
  if (migrationMessage.value) return migrationMessage.value
  if (migrationStage.value) return `Migration: ${migrationStage.value}…`
  return 'Migrating…'
})

// === Telling the devices (live SSE-driven) ===
const transferTask = computed(() => (gateway.task?.name === 'transfer_groups' ? gateway.task : null))
const transferring = computed(() => transferTask.value?.state === 'running')
/** Set while a transfer runs that was started here. */
const startedTransfer = ref(false)

watch(
  () => transferTask.value?.state,
  (state) => {
    if (!startedTransfer.value || (state !== 'done' && state !== 'error')) return
    startedTransfer.value = false
    if (state === 'error') {
      toast.error(`Sending the group numbers failed: ${transferTask.value?.last_error || 'unknown error'}`)
      return
    }
    const r = (transferTask.value?.result ?? {}) as {
      changed?: number
      skipped_offline?: number
      timed_out?: number
    }
    const missed = (r.skipped_offline ?? 0) + (r.timed_out ?? 0)
    const told = `${count(r.changed ?? 0, 'device')} confirmed the new number.`
    if (missed === 0) toast.show(told)
    else toast.error(`${told} ${missed} not reached, they get it as soon as they answer.`)
  },
)

function count(n: number, what: string): string {
  return `${n} ${what}${n === 1 ? '' : 's'}`
}

// Live lookup so the draggable rows' badges always read the
// canonical network binding from the store, not the stale snapshot
// in the draft. After SSE refreshes ``groups.groups`` on
// migration done, the badge updates automatically.
//
// A group with no ``network_id`` is network-agnostic (empty / not yet
// bound to a network): return ``null`` so the badge renders the neutral
// "Unbound" chip rather than misleadingly claiming the default RF
// network. The first device that joins stamps the group's network
// (server-side ``reconcile_group_network``); an emptied group reverts
// to unbound.
function currentNetworkOf(gid: number): string | null {
  const g = groups.groups.find((entry) => entry.id === gid)
  return g?.network_id ?? null
}

// Reset both workflows every time the dialog opens so a previous
// uncommitted state doesn't leak in. ``pendingMove`` deliberately
// does NOT reset on open — if a migration is mid-flight when the
// operator reopens, we want the watcher to still see its completion
// and fire the toast.
watch(
  () => props.open,
  async (next) => {
    if (!next) return
    applying.value = false
    moveSubmitting.value = false
    showPreview.value = false
    carryReferences.value = true
    selectedIds.value = new Set()
    offlineMode.value = 'block'
    offlineBlock.value = null
    await groups.load()
    if (scenes.items.length === 0) await scenes.load()
    if (networks.networks.length === 0) await networks.load()
    startDraft()
    // Default target = first available network. Operator can always
    // change; this just spares the empty-state.
    const first = networks.networks[0]
    targetNetworkId.value = first?.id ?? ''
    await nextTick()
  },
)

// Task-completion watcher. The migration runs server-side; SSE
// pushes ``state`` transitions onto ``gateway.task``. When OUR
// task lands in a terminal state, finish the dialog-side cycle:
// reset the selection and surface a toast that mirrors the
// originating operator click. The ``pendingMove`` guard ensures
// we don't fire a toast for a task started by another tab.
watch(
  () => migrationTask.value?.state,
  async (state, prevState) => {
    if (prevState !== 'running') return
    if (state !== 'done' && state !== 'error') return
    selectedIds.value = new Set()
    offlineBlock.value = null
    offlineMode.value = 'block'
    if (pendingMove.value !== null) {
      if (state === 'done') {
        const { count, targetLabel } = pendingMove.value
        toast.show(
          `Moved ${count} group${count === 1 ? '' : 's'} to ${targetLabel}.`,
        )
      } else {
        const err = migrationTask.value?.last_error || 'unknown error'
        toast.error(`Move failed: ${err}`)
      }
      pendingMove.value = null
    }
  },
)

// === Numbers: preview and apply ===

interface AffectedScene {
  key: string
  label: string
  actionCount: number
  /** One of its targets is to be deleted. */
  losesGroup: boolean
}

const affectedScenes = computed<AffectedScene[]>(() => {
  const { mapping } = change.value
  if (mapping.size === 0) return []
  const out: AffectedScene[] = []
  for (const scene of scenes.items as Scene[]) {
    const touched = (scene.actions ?? []).filter((action) =>
      [...groupsOfAction(action)].some((id) => mapping.has(id)),
    )
    if (touched.length > 0) {
      out.push({
        key: scene.key,
        label: scene.label || scene.key,
        actionCount: touched.length,
        losesGroup: touched.some((a) => [...groupsOfAction(a)].some((id) => deleting.value.has(id))),
      })
    }
  }
  return out
})

const affectedActionTotal = computed(() =>
  affectedScenes.value.reduce((acc, s) => acc + s.actionCount, 0),
)

const sceneSummary = computed(() => {
  const n = affectedScenes.value.length
  if (n === 0) return 'No scene names one of these groups.'
  const what = `${count(n, 'scene')} (${count(affectedActionTotal.value, 'action')})`
  return carryReferences.value ? `${what} will be updated.` : `${what} keep the old numbers.`
})

const groupSummary = computed(() => {
  const parts: string[] = []
  if (renumbered.value > 0) {
    parts.push(`${count(renumbered.value, 'group')} ${renumbered.value === 1 ? 'gets' : 'get'} a new number`)
  }
  const n = change.value.delete.length
  if (n > 0) parts.push(`${count(n, 'group')} ${n === 1 ? 'is' : 'are'} deleted`)
  return parts.length > 0 ? `${parts.join(', ')}.` : 'Free numbers at the end are closed.'
})

const deviceSummary = computed(() => {
  const { total, offline } = concerned.value
  if (total === 0) return 'No device needs a message.'
  const line = `${count(total, 'device')} ${total === 1 ? 'needs' : 'need'} a new number`
  if (offline === 0) return `${line}, one message each.`
  return `${line}. ${offline} of them ${
    offline === 1 ? 'is offline and gets it when it answers' : 'are offline and get it when they answer'
  } again.`
})

const applyDisabled = computed(() => !isDirty.value || applying.value || outdated.value || gateway.busy)

async function onApply() {
  if (applyDisabled.value) return
  applying.value = true
  startedTransfer.value = true
  try {
    const r = await groups.applyLayout(change.value, baseRevision.value, carryReferences.value)
    if (!r?.ok) {
      startedTransfer.value = false
      toast.error(`Nothing was changed: ${r?.error || (r?.busy ? 'another task is running.' : 'unknown error')}`)
      return
    }
    if (!r.task) startedTransfer.value = false
    startDraft()
    const parts = ['Groups updated.']
    if (r.scenes_changed) parts.push(`${count(r.scenes_changed, 'scene')} updated.`)
    if (r.task) parts.push('Telling the devices…')
    else if (r.devices_offline) {
      parts.push(`${count(r.devices_offline, 'device')} offline, they get their number when they answer.`)
    }
    toast.show(parts.join(' '))
  } finally {
    applying.value = false
  }
}

// === Move logic ===// === Move logic ===

function canSelectGroup(g: Group): boolean {
  return !g.static && g.id !== 0
}

function isSelected(g: Group): boolean {
  return selectedIds.value.has(g.id)
}

function toggleSelected(g: Group, checked: boolean) {
  if (!canSelectGroup(g)) return
  const next = new Set(selectedIds.value)
  if (checked) next.add(g.id)
  else next.delete(g.id)
  selectedIds.value = next
}

const selectable = computed<Group[]>(() => layout.value.rows.flatMap((row) => (row.group ? [row.group] : [])))
const allSelectableSelected = computed(
  () => selectable.value.length > 0 && selectable.value.every((g) => selectedIds.value.has(g.id)),
)

function toggleSelectAll(checked: boolean) {
  if (checked) {
    selectedIds.value = new Set(selectable.value.map((g) => g.id))
  } else {
    selectedIds.value = new Set()
  }
}

// Move is gated on a selection, a target, and the absence of an
// in-flight task. The brief moveSubmitting window covers the POST
// itself; once the server returns the task handle the watcher /
// migrationRunning takes over.
const moveDisabled = computed(() =>
  moveSubmitting.value ||
  migrationRunning.value ||
  transferring.value ||
  isDirty.value ||
  selectedIds.value.size === 0 ||
  !targetNetworkId.value,
)

// Kicks off the POST. Success path returns ``{ok, task}`` and
// transitions the dialog into the live-progress state — the actual
// migration finishes on the SSE channel and the task-state watcher
// resets local state + fires the toast. Synchronous failure paths
// (offline_block 400, busy 409, etc.) are handled inline here
// because they never start a task.
async function runMove(mode: 'block' | 'skip' | 'force'): Promise<void> {
  if (selectedIds.value.size === 0 || !targetNetworkId.value) return
  moveSubmitting.value = true
  try {
    const ids = Array.from(selectedIds.value)
    const targetLabel = networks.nameOf(targetNetworkId.value)
    const r = await groups.setGroupsNetwork(ids, targetNetworkId.value, mode)
    if (r?.ok) {
      // Task is now ticking server-side. Stash the originating
      // context so the watcher's terminal-state branch can fire a
      // toast that reflects this click.
      pendingMove.value = { count: ids.length, targetLabel }
      offlineBlock.value = null
      return
    }
    const detail = (r as { detail?: { code?: string; offline_macs?: string[] } }).detail
    if (detail?.code === 'offline_block' && Array.isArray(detail.offline_macs)) {
      // 400 from the synchronous pre-check — no task was started.
      // Surface the offline-fallback panel; the operator can retry
      // with Skip / Force.
      offlineBlock.value = detail.offline_macs
      return
    }
    toast.error(`Move failed: ${r?.error || 'unknown'}`)
    offlineBlock.value = null
  } finally {
    moveSubmitting.value = false
  }
}

async function onApplyMove() {
  offlineBlock.value = null
  await runMove(offlineMode.value)
}

async function onSkipOffline() {
  await runMove('skip')
}

async function onForceOffline() {
  await runMove('force')
}

// === Closing ===
useBeforeUnloadGuard(() => props.open && isDirty.value)

async function close() {
  if (isDirty.value && !applying.value) {
    const discard = await confirm.confirm(
      'The new group numbers have not been applied. Discard them and close?',
      { title: 'Discard changes?', okLabel: 'Discard', cancelLabel: 'Keep editing', variant: 'destructive' },
    )
    if (!discard) return
  }
  emit('update:open', false)
}

const itemKey = (row: LayoutRow) => row.key
</script>

<template>
  <Dialog :open="open" @update:open="(v) => (v ? emit('update:open', v) : close())">
    <DialogContent class="w-[min(720px,96vw)]">
      <DialogHeader>
        <DialogTitle>Manage groups</DialogTitle>
        <DialogDescription>
          Drag groups to give them another number, delete groups or close free
          numbers. Nothing changes until you apply it, then each device gets at
          most one message.
        </DialogDescription>
      </DialogHeader>

      <div class="grid gap-4">
        <!-- Locked rows (Group 0 + any static group) -->
        <section
          v-if="lockedGroups.length > 0"
          class="rounded-md border border-border bg-card/40 p-2"
        >
          <ul class="m-0 flex list-none flex-col gap-1 p-0">
            <li
              v-for="g in lockedGroups"
              :key="g.id"
              class="flex items-center gap-2 rounded-md px-2 py-1.5 text-sm text-muted-foreground"
              :title="g.id === 0 ? 'Unconfigured — anchor (locked)' : 'Static group (locked)'"
            >
              <!-- Disabled checkbox to keep horizontal alignment with
                   the selectable rows below. -->
              <input
                type="checkbox"
                class="h-4 w-4 accent-primary"
                disabled
                aria-label="Static group (not selectable)"
              />
              <Lock class="h-3.5 w-3.5" />
              <span class="tabular-nums">{{ g.id }}</span>
              <span class="truncate">{{ g.name || `Group ${g.id}` }}</span>
            </li>
          </ul>
        </section>

        <!-- Reorderable + selectable rows -->
        <section class="rounded-md border border-border bg-card/40 p-2">
          <!-- Header with select-all checkbox. Hidden when there's
               nothing to select. -->
          <div
            v-if="layout.rows.length > 0"
            class="mb-1 flex items-center gap-2 px-2 text-xs text-muted-foreground"
          >
            <input
              type="checkbox"
              class="h-4 w-4 accent-primary"
              :checked="allSelectableSelected"
              :aria-label="allSelectableSelected ? 'Deselect all' : 'Select all'"
              @change="(ev) => toggleSelectAll((ev.target as HTMLInputElement).checked)"
            />
            <span class="flex-auto">
              <template v-if="selectedIds.size > 0">{{ selectedIds.size }} selected</template>
              <template v-else>Number and group</template>
            </span>
            <Button
              v-if="selectedIds.size > 0"
              type="button"
              variant="secondary"
              :disabled="applying"
              @click="onDelete(selectedIds)"
            >
              Delete selected
            </Button>
            <Button
              v-if="gapCount > 0"
              type="button"
              variant="secondary"
              :disabled="applying"
              title="Groups behind a free number move up"
              @click="onCloseGaps()"
            >
              Close gaps ({{ gapCount }})
            </Button>
          </div>
          <draggable
            v-if="layout.rows.length > 0"
            :model-value="layout.rows"
            :item-key="itemKey"
            :disabled="applying"
            handle=".rl-grip"
            animation="150"
            class="m-0 flex list-none flex-col gap-1 p-0"
            tag="ul"
            @update:model-value="onDragged"
          >
            <template #item="{ element, index }: { element: LayoutRow; index: number }">
              <li
                v-if="element.group"
                class="flex items-center gap-2 rounded-md bg-card/60 px-2 py-1.5 text-sm"
                :class="isSelected(element.group) ? 'ring-1 ring-accent/60' : ''"
              >
                <input
                  type="checkbox"
                  class="h-4 w-4 accent-primary"
                  :checked="isSelected(element.group)"
                  :aria-label="`Select group ${element.group.name || element.group.id}`"
                  @change="(ev) => toggleSelected(element.group!, (ev.target as HTMLInputElement).checked)"
                />
                <button
                  type="button"
                  class="rl-grip cursor-grab rounded p-0.5 text-muted-foreground hover:text-foreground active:cursor-grabbing"
                  title="Drag to give it another number"
                  aria-label="Drag to give it another number"
                >
                  <GripVertical class="h-4 w-4" />
                </button>
                <span class="w-7 text-right tabular-nums text-muted-foreground">{{ numbers[index] }}</span>
                <span class="min-w-0 flex-auto truncate">
                  {{ element.group.name || `Group ${element.group.id}` }}
                  <span v-if="numbers[index] !== element.group.id" class="text-xs text-accent">
                    was {{ element.group.id }}
                  </span>
                </span>
                <span class="flex-none text-xs tabular-nums text-muted-foreground">
                  {{ count(deviceCount(element.group.id), 'device') }}
                </span>
                <span
                  class="flex-none rounded px-1.5 py-0.5 text-[10px] font-medium"
                  :class="networks.colorOf(currentNetworkOf(element.group.id))"
                  :title="`Current network: ${networks.nameOf(currentNetworkOf(element.group.id))}`"
                >
                  {{ networks.nameOf(currentNetworkOf(element.group.id)) }}
                </span>
                <button
                  type="button"
                  class="flex-none rounded p-0.5 text-muted-foreground hover:text-err"
                  :title="`Delete group ${element.group.name}`"
                  :aria-label="`Delete group ${element.group.name}`"
                  :disabled="applying"
                  @click="onDelete(new Set([element.group.id]))"
                >
                  <Trash2 class="h-3.5 w-3.5" />
                </button>
              </li>
              <li
                v-else
                class="flex items-center gap-2 rounded-md border border-dashed border-border px-2 py-1 text-xs text-muted-foreground"
              >
                <span class="w-4" />
                <button
                  type="button"
                  class="rl-grip cursor-grab rounded p-0.5 hover:text-foreground active:cursor-grabbing"
                  title="Drag the free number to another place"
                  aria-label="Drag the free number to another place"
                >
                  <GripVertical class="h-4 w-4" />
                </button>
                <span class="w-7 text-right text-sm tabular-nums">{{ numbers[index] }}</span>
                <span class="min-w-0 flex-auto truncate">
                  <template v-if="element.deleting">
                    <s>{{ element.deleting.name }}</s> will be deleted, the number stays free
                  </template>
                  <template v-else>free</template>
                </span>
                <button
                  v-if="element.deleting"
                  type="button"
                  class="flex-none rounded p-0.5 hover:text-foreground"
                  :title="`Keep group ${element.deleting.name}`"
                  :aria-label="`Keep group ${element.deleting.name}`"
                  :disabled="applying"
                  @click="onKeep(element.deleting.id)"
                >
                  <Undo2 class="h-3.5 w-3.5" />
                </button>
                <button
                  type="button"
                  class="flex-none rounded p-0.5 hover:text-foreground"
                  title="Close this number, the groups behind it move up"
                  aria-label="Close this number, the groups behind it move up"
                  :disabled="applying"
                  @click="onCloseGaps(element.key)"
                >
                  <X class="h-3.5 w-3.5" />
                </button>
              </li>
            </template>
          </draggable>
          <p v-else class="px-2 py-3 text-center text-xs text-muted-foreground">
            No groups yet. Add one from the sidebar first.
          </p>
          <ul v-if="layout.closed.length > 0" class="m-0 mt-2 list-none p-0 text-xs text-muted-foreground">
            <li v-for="g in layout.closed" :key="g.id" class="flex items-center gap-2 px-2 py-0.5">
              <span class="min-w-0 flex-auto truncate"><s>{{ g.name }}</s> (was {{ g.id }}) will be deleted</span>
              <button
                type="button"
                class="flex-none rounded p-0.5 hover:text-foreground"
                :title="`Keep group ${g.name}, at the end of the list`"
                :aria-label="`Keep group ${g.name}, at the end of the list`"
                :disabled="applying"
                @click="onKeep(g.id)"
              >
                <Undo2 class="h-3.5 w-3.5" />
              </button>
            </li>
          </ul>
        </section>

        <!-- Carry-references toggle (reorder workflow) -->
        <section class="rounded-md border border-border bg-card/40 p-3 text-sm">
          <label class="flex items-start gap-2">
            <input
              v-model="carryReferences"
              type="checkbox"
              class="mt-0.5 h-4 w-4 accent-primary"
            />
            <span>
              <span class="font-medium">Update the scenes</span>
              <span class="block text-xs text-muted-foreground">
                Recommended. Scenes keep targeting the same groups, and
                "Unconfigured" in place of a deleted one. Uncheck only if the
                scenes shall keep the numbers and target whichever group has
                them then.
              </span>
            </span>
          </label>
        </section>

        <!-- What applying the draft means -->
        <section
          v-if="isDirty"
          class="rounded-md border border-border bg-card/40 p-3 text-sm"
          aria-live="polite"
        >
          <p class="m-0">{{ groupSummary }}</p>
          <p class="m-0 mt-1">{{ deviceSummary }}</p>
          <div class="mt-1 flex items-center justify-between gap-2">
            <span>{{ sceneSummary }}</span>
            <button
              v-if="affectedScenes.length > 0"
              type="button"
              class="text-xs text-muted-foreground hover:text-foreground"
              @click="showPreview = !showPreview"
            >
              {{ showPreview ? 'Hide details' : 'Show details' }}
            </button>
          </div>
          <ul
            v-if="showPreview && affectedScenes.length > 0"
            class="mt-2 list-none p-0 text-xs text-muted-foreground"
          >
            <li
              v-for="s in affectedScenes"
              :key="s.key"
              class="flex items-center justify-between gap-2 py-0.5"
            >
              <span class="truncate">{{ s.label }}</span>
              <span class="tabular-nums">
                <span v-if="s.losesGroup" class="text-warn">targets a deleted group • </span>
                {{ count(s.actionCount, 'action') }}
              </span>
            </li>
          </ul>
          <p v-if="outdated" class="mt-2 text-warn">
            The groups have been changed elsewhere in the meantime. Reset to
            continue with the present ones.
          </p>
        </section>

        <p v-if="unconfirmed.length > 0" class="m-0 text-xs text-warn">
          Group not confirmed yet, may still react to the previous one:
          {{ unconfirmed.map((d) => d.name || d.addr).join(', ') }}. It is sent again as soon as the device
          answers.
        </p>

        <div class="flex items-center justify-end gap-2">
          <span v-if="transferring" class="flex min-w-0 flex-auto items-center gap-2 text-xs" role="status">
            <Loader2 class="h-4 w-4 shrink-0 animate-spin text-accent" />
            Telling the devices: {{ transferTask?.meta?.index ?? 0 }} / {{ transferTask?.meta?.total ?? 0 }}
          </span>
          <Button type="button" variant="secondary" :disabled="applying || !isDirty" @click="startDraft">
            Reset
          </Button>
          <Button type="button" variant="brand" :disabled="applyDisabled" @click="onApply">
            {{ applying ? 'Applying…' : 'Apply' }}
          </Button>
        </div>

        <!-- Move-to-network section. Always visible so the operator
             discovers it; the Move button is disabled until they pick
             groups + a target network. -->
        <section class="rounded-md border border-border bg-card/40 p-3 text-sm">
          <div class="mb-2 font-medium">Move selected groups to a different network</div>
          <p class="mb-2 text-xs text-muted-foreground">
            Online member devices are reconfigured to the target network's RF
            settings and reboot (~5 s offline). Any persisted gateway binding
            on the device is cleared automatically — the node re-pairs with
            the target gateway on first contact after boot.
          </p>
          <p v-if="isDirty" class="mb-2 text-xs text-warn">Apply or reset the new numbers first.</p>
          <div class="grid gap-2 sm:grid-cols-[1fr_auto_auto]">
            <label class="flex items-center gap-2">
              <span class="shrink-0 text-xs text-muted-foreground">Target:</span>
              <select
                v-model="targetNetworkId"
                class="flex-auto rounded border border-border bg-background px-1.5 py-1 text-sm"
                :disabled="moveSubmitting || migrationRunning"
              >
                <option v-if="networks.networks.length === 0" value="" disabled>
                  No networks configured
                </option>
                <option
                  v-for="n in networks.networks"
                  :key="n.id"
                  :value="n.id"
                >
                  {{ n.name }}
                </option>
              </select>
            </label>
            <label class="flex items-center gap-2">
              <span class="shrink-0 text-xs text-muted-foreground">Offline:</span>
              <select
                v-model="offlineMode"
                class="rounded border border-border bg-background px-1.5 py-1 text-sm"
                :disabled="moveSubmitting || migrationRunning"
                title="How to handle offline member devices"
              >
                <option value="block">Block</option>
                <option value="skip">Skip</option>
                <option value="force">Force</option>
              </select>
            </label>
            <Button
              type="button"
              variant="brand"
              :disabled="moveDisabled"
              @click="onApplyMove"
            >
              {{ moveSubmitting
                ? 'Starting…'
                : migrationRunning
                  ? 'Migrating…'
                  : selectedIds.size === 0
                    ? 'Move selected'
                    : `Move ${selectedIds.size} selected` }}
            </Button>
          </div>

          <!-- Live progress panel — visible while OUR migration task
               is running on the server. Stage + index/total come
               straight from the TaskManager snapshot the SSE channel
               keeps in sync. -->
          <div
            v-if="migrationRunning"
            class="mt-3 flex items-center gap-2 rounded-md border border-accent/30 bg-accent/10 p-2 text-xs"
            role="status"
            aria-live="polite"
          >
            <Loader2 class="h-4 w-4 shrink-0 animate-spin text-accent" />
            <span class="min-w-0 flex-auto truncate">{{ migrationLabel }}</span>
            <span
              v-if="migrationTotal > 0"
              class="shrink-0 tabular-nums text-muted-foreground"
            >
              {{ migrationIndex }} / {{ migrationTotal }}
            </span>
          </div>

          <!-- Offline-block fallback panel. Server returns the list
               of offline macs; offer Skip / Force to retry without
               leaving the dialog. -->
          <div
            v-if="offlineBlock !== null"
            class="mt-3 rounded-md border border-warn/40 bg-warn/10 p-2 text-xs"
          >
            <div class="mb-1 font-medium text-warn">
              {{ offlineBlock.length }} member device{{ offlineBlock.length === 1 ? ' is' : 's are' }} offline
            </div>
            <div class="mb-2 max-h-20 overflow-auto break-all font-mono text-[10px] text-muted-foreground">
              {{ offlineBlock.join(', ') }}
            </div>
            <div class="flex flex-wrap items-center gap-2">
              <Button
                type="button"
                variant="secondary"
                :disabled="moveSubmitting || migrationRunning"
                title="Flip metadata for offline devices; skip wire push. Channel Scan recovers them later."
                @click="onSkipOffline"
              >
                Skip offline
              </Button>
              <Button
                type="button"
                variant="secondary"
                :disabled="moveSubmitting || migrationRunning"
                title="Try the wire push for offline devices too (longer timeouts; unlikely to succeed if they're truly offline)."
                @click="onForceOffline"
              >
                Force offline
              </Button>
              <span class="text-muted-foreground">
                or bring devices online and click Move again.
              </span>
            </div>
          </div>
        </section>
      </div>

      <DialogFooter>
        <Button
          type="button"
          variant="secondary"
          :disabled="applying || moveSubmitting"
          @click="close"
        >
          Close
        </Button>
      </DialogFooter>
    </DialogContent>
  </Dialog>
</template>
