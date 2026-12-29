<script setup lang="ts">
/**
 * Search for devices, look at who has answered, and put them in a group.
 *
 * The search itself moves nothing: a device the host knows gets its stored
 * group back if it has restarted, everything else stays as it is until the
 * operator picks devices and a group in the result list.
 */
import { computed, reactive, ref, watch } from 'vue'
import { until } from '@vueuse/core'

import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Button } from '@/components/ui/button'
import WaitRow from '@/components/WaitRow.vue'
import { apiPost } from '@/api/client'
import type { DiscoverResult, FoundDevice, TaskSnapshot } from '@/api/types'
import { useDevicesStore } from '@/stores/devices'
import { useGroupsStore } from '@/stores/groups'
import { useGatewayStore } from '@/stores/gateway'
import { useNetworksStore } from '@/stores/networks'
import { useToast } from '@/composables/useToast'
import { useTaskNavigationGuard } from '@/composables/useTaskNavigationGuard'
import { useTaskWaits } from '@/composables/useTaskWaits'
import {
  assignState,
  assignText,
  groupFits,
  needsGroup,
  networksOf,
  outcomeText,
} from '@/utils/searchResult'

const props = defineProps<{ open: boolean }>()
const emit = defineEmits<{ (e: 'update:open', value: boolean): void }>()

const devices = useDevicesStore()
const groups = useGroupsStore()
const gateway = useGatewayStore()
const networks = useNetworksStore()
const toast = useToast()

const NEW_GROUP = 'new'

// ---- step 1: search --------------------------------------------------

const searchIn = ref<number | 'all'>(0)
const searching = ref(false)
const result = ref<DiscoverResult | null>(null)
const searchError = ref('')
/** The task before may still be there when the search has just been started. */
const taskWaits = useTaskWaits()
const waits = computed(() => (gateway.discoverBusy ? taskWaits.value : []))

/** Group 0 has an entry of its own. */
const configuredGroups = computed(() => groups.selectableGroups.filter((g) => g.id !== 0))

// The dialog stays open while a search or an assignment runs, because the
// result would be lost. Both are short, so there is no Cancel.
const locked = computed(() => searching.value || assigning.value)
useTaskNavigationGuard(() => gateway.discoverBusy, {
  reason: 'A search for devices is running. If you leave now, its result list is lost (the search itself completes). Continue anyway?',
})

watch(
  () => props.open,
  (next) => {
    if (!next) return
    searchIn.value = 0
    reset()
  },
)

function reset() {
  result.value = null
  searchError.value = ''
  selected.value = new Set()
  applied.clear()
  target.value = null
  newGroupName.value = ''
}

/** Wait for a task. Returns null when another one has taken its place, or the
 *  host has restarted. ``before`` is the id of the task before it: the page may
 *  still have that one when the answer to the request is there. */
async function finished(started: TaskSnapshot, before: number | undefined): Promise<TaskSnapshot | null> {
  let seen = false
  const task = await until(() => gateway.task).toMatch((t) => {
    if (t.id !== started.id) return seen || t.id !== before
    seen = true
    return t.state !== 'running'
  })
  return task.id === started.id ? (task as TaskSnapshot) : null
}

async function onSearch() {
  reset()
  searching.value = true
  try {
    const before = gateway.task.id
    const r = await apiPost('/api/discover', { discoveryGroup: searchIn.value })
    if (!r?.ok) {
      searchError.value = r?.busy ? 'Another task is running. Try again shortly.' : String(r?.error || 'unknown error')
      return
    }
    const task = await finished(r.task as TaskSnapshot, before)
    if (task?.state === 'done' && task.result) {
      // The table shows the groups the host has now, not those of before.
      await Promise.allSettled([devices.load(), groups.load()])
      const found = task.result as unknown as DiscoverResult
      result.value = found
      selected.value = new Set(found.nodes.filter(needsGroup).map((d) => d.addr))
    } else {
      searchError.value = task?.last_error || 'The result is not available any more. Search again.'
    }
  } finally {
    searching.value = false
  }
}

// ---- step 2: result and assignment ------------------------------------

const selected = ref<Set<string>>(new Set())
const target = ref<number | typeof NEW_GROUP | null>(null)
const newGroupName = ref('')
const assigning = ref(false)
/** Device -> the group it was assigned to here. */
const applied = reactive(new Map<string, number>())

const known = computed(() => new Map(devices.devices.map((d) => [d.addr, d])))
const rows = computed(() => result.value?.nodes ?? [])
const allSelected = computed(() => rows.value.length > 0 && selected.value.size === rows.value.length)
const selectedNetworks = computed(() => networksOf(rows.value.filter((d) => selected.value.has(d.addr))))

function groupLabel(id: number): string {
  if (id === 0) return 'none'
  const group = groups.groups.find((g) => g.id === id)
  return group ? `${id}: ${group.name}` : String(id)
}

function groupHere(d: FoundDevice): number {
  return Number(known.value.get(d.addr)?.groupId ?? d.group)
}

function isPending(d: FoundDevice): boolean {
  return known.value.get(d.addr)?.group_pending ?? d.outcome === 'not_confirmed'
}

function happened(d: FoundDevice): string {
  const to = applied.get(d.addr)
  if (to === undefined) return outcomeText(d)
  return assignText(assignState(known.value.get(d.addr), to, assigning.value), to)
}

function toggle(addr: string, on: boolean) {
  const next = new Set(selected.value)
  if (on) next.add(addr)
  else next.delete(addr)
  selected.value = next
}

function toggleAll(on: boolean) {
  selected.value = new Set(on ? rows.value.map((d) => d.addr) : [])
}

const targetGroup = computed(() =>
  typeof target.value === 'number' ? groups.groups.find((g) => g.id === target.value) : undefined,
)

/** Why "Apply" is not possible. Empty when it is. */
const obstacle = computed(() => {
  if (selected.value.size === 0) return 'Select the devices to assign.'
  if (target.value !== 0 && selectedNetworks.value.length > 1) {
    const names = selectedNetworks.value.map((id) => networks.nameOf(id)).join(', ')
    return `The selected devices are in different networks (${names}). A group belongs to one network, so assign them one network at a time.`
  }
  if (target.value === null) return 'Choose a group.'
  if (target.value === NEW_GROUP) return newGroupName.value.trim() ? '' : 'Enter a name for the new group.'
  if (!targetGroup.value) return 'This group does not exist any more. Choose another one.'
  if (!groupFits(targetGroup.value, selectedNetworks.value)) {
    return `Group ${targetGroup.value.name} belongs to the network ${networks.nameOf(targetGroup.value.network_id)}.`
  }
  return ''
})

async function onApply() {
  if (obstacle.value || locked.value) return
  const macs = rows.value.map((d) => d.addr).filter((addr) => selected.value.has(addr))
  assigning.value = true
  try {
    let to: number
    if (target.value === NEW_GROUP) {
      const created = await apiPost('/api/groups/create', { name: newGroupName.value.trim() })
      if (!created?.ok) {
        toast.error(`The group was not created: ${created?.error || 'unknown error'}`)
        return
      }
      to = Number(created.id)
      await groups.load()
      // It exists now. A second try must not create it again.
      target.value = to
      newGroupName.value = ''
    } else {
      to = Number(target.value)
    }
    const before = gateway.task.id
    const r = await devices.bulkSetGroup(macs, to)
    if (!r?.ok) {
      toast.error(r?.busy
        ? 'Nothing was assigned, another task is running. Try again shortly.'
        : `Nothing was assigned: ${r?.error || 'unknown error'}`)
      return
    }
    for (const mac of macs) applied.set(mac, to)
    selected.value = new Set()
    await finished(r.task as TaskSnapshot, before)
    await Promise.allSettled([devices.load(), groups.load()])
  } finally {
    assigning.value = false
  }
}

function close() {
  emit('update:open', false)
}
</script>

<template>
  <Dialog :open="open" @update:open="(v) => emit('update:open', v)">
    <DialogContent :class="result ? 'w-[min(960px,96vw)]' : ''" :lock-close="locked">
      <DialogHeader>
        <DialogTitle>Discover Devices</DialogTitle>
        <DialogDescription>
          <template v-if="result">
            The search assigns no new groups. To do that, select devices and choose a group below.
          </template>
          <template v-else>
            Lists the devices in range. A device without a group answers by default, which is the state of every
            device after it was switched on. Known devices then get their group back.
          </template>
        </DialogDescription>
      </DialogHeader>

      <!-- ===== Search ===== -->
      <form v-if="!result" class="grid gap-4" @submit.prevent="onSearch">
        <div class="grid grid-cols-[160px_1fr] items-center gap-3">
          <label for="discover-in" class="text-sm">Discover in:</label>
          <select id="discover-in" v-model="searchIn" :disabled="searching" class="h-9 rounded-md border border-input bg-background px-3 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
            <option :value="0">Unconfigured (group 0) — default</option>
            <option v-for="g in configuredGroups" :key="g.id" :value="g.id">
              Group {{ g.id }}: {{ g.name }}
            </option>
            <option value="all">All groups (every device answers)</option>
          </select>
        </div>

        <div v-if="searching" class="grid gap-3">
          <WaitRow v-for="w in waits" :key="w.wait.gateway_id" :name="w.name" :wait="w.wait" />
          <p class="text-sm text-muted-foreground" role="status">
            {{ waits.length > 0 && waits.every((w) => w.wait.done)
              ? 'Search finished, preparing the result…'
              : 'A bar is full again after every answer. The search is over when all bars are empty.' }}
          </p>
        </div>
        <p v-else-if="searchError" class="text-sm text-red-400">{{ searchError }}</p>

        <DialogFooter>
          <Button
            type="button"
            variant="secondary"
            :disabled="locked"
            :title="locked ? 'Wait for the search to finish' : 'Close the dialog'"
            @click="close"
          >
            Close
          </Button>
          <Button variant="run" type="submit" :disabled="searching || gateway.busy">
            {{ searching ? 'Searching…' : 'Start' }}
          </Button>
        </DialogFooter>
      </form>

      <!-- ===== Result ===== -->
      <form v-else class="grid gap-4 text-sm" @submit.prevent="onApply">
        <p v-if="rows.length === 0">
          No device answered.
          <template v-if="result.discoveryGroup === 0">
            Only devices without a group answer this search, so this is normal when all devices have theirs. Search in
            "All groups" to see every device in range.
          </template>
        </p>
        <template v-else>
          <div class="max-h-[50vh] overflow-auto">
            <table class="w-full">
              <thead>
                <tr class="text-left text-muted-foreground">
                  <th class="w-8 pb-1">
                    <input
                      type="checkbox"
                      aria-label="Select all devices"
                      :checked="allSelected"
                      :disabled="assigning"
                      @change="(ev) => toggleAll((ev.target as HTMLInputElement).checked)"
                    />
                  </th>
                  <th class="pb-1">Device</th>
                  <th class="pb-1">Network</th>
                  <th class="pb-1" title="What the device said when it answered the search">Reported group</th>
                  <th class="pb-1" title="The group the host has stored for the device">Group here</th>
                  <th class="pb-1">What happened</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="d in rows" :key="d.addr" class="border-t border-border/50 align-top">
                  <td class="py-1.5">
                    <input
                      type="checkbox"
                      :aria-label="`Select ${d.name || d.addr}`"
                      :checked="selected.has(d.addr)"
                      :disabled="assigning"
                      @change="(ev) => toggle(d.addr, (ev.target as HTMLInputElement).checked)"
                    />
                  </td>
                  <td class="py-1.5 pr-3">
                    {{ known.get(d.addr)?.name || d.name || d.addr }}
                    <div class="mono text-muted-foreground">{{ d.addr }}</div>
                  </td>
                  <td class="py-1.5 pr-3">{{ networks.nameOf(d.network_id) }}</td>
                  <td class="py-1.5 pr-3">{{ groupLabel(d.reported) }}</td>
                  <td class="py-1.5 pr-3">
                    {{ groupLabel(groupHere(d)) }}
                    <span v-if="isPending(d)" class="tag off whitespace-nowrap">not confirmed</span>
                  </td>
                  <td class="py-1.5">{{ happened(d) }}</td>
                </tr>
              </tbody>
            </table>
          </div>

          <div class="flex flex-wrap items-center gap-3 border-t border-border/50 pt-3">
            <label for="discover-target">Assign {{ selected.size }} selected to:</label>
            <select id="discover-target" v-model="target" :disabled="assigning" class="h-9 rounded-md border border-input bg-background px-3 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
              <option :value="null" disabled>Choose a group…</option>
              <option :value="0">0: Unconfigured</option>
              <option
                v-for="g in configuredGroups"
                :key="g.id"
                :value="g.id"
                :disabled="!groupFits(g, selectedNetworks)"
              >
                {{ g.id }}: {{ g.name }}{{ groupFits(g, selectedNetworks) ? '' : ` (network ${networks.nameOf(g.network_id)})` }}
              </option>
              <option :value="NEW_GROUP">New group…</option>
            </select>
            <input
              v-if="target === NEW_GROUP"
              v-model="newGroupName"
              aria-label="Name of the new group"
              placeholder="Name of the new group"
              :disabled="assigning"
              class="h-9 rounded-md border border-input bg-background px-3 text-sm placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            />
            <Button variant="run" type="submit" :disabled="!!obstacle || assigning || gateway.busy" :title="obstacle">
              {{ assigning ? 'Applying…' : 'Apply' }}
            </Button>
          </div>
          <p v-if="obstacle && selected.size > 0 && target !== null" class="text-amber-400">{{ obstacle }}</p>
        </template>

        <DialogFooter>
          <Button type="button" variant="secondary" :disabled="locked" @click="close">Close</Button>
          <Button type="button" :disabled="locked" @click="reset">New search</Button>
        </DialogFooter>
      </form>
    </DialogContent>
  </Dialog>
</template>
