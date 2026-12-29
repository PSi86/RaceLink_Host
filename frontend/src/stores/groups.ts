import { defineStore } from 'pinia'
import { useStorage } from '@vueuse/core'
import { computed, ref } from 'vue'

import { apiGet, apiPost } from '@/api/client'
import type { Group, GroupNumbersResponse, GroupsResponse } from '@/api/types'

export const useGroupsStore = defineStore('groups', () => {
  const groups = ref<Group[]>([])
  const slots = ref(1)
  const reserved = ref<number[]>([])
  const revision = ref<string | undefined>(undefined)

  // Mirrors ``state.selGroupId`` in legacy ``racelink.js``: persisted in
  // localStorage so the operator's filter survives a reload, validated
  // against the freshly-loaded list, falling back to the first group.
  const selGroupId = useStorage<number | null>('rlSelGroupId', null, undefined, {
    serializer: {
      read: (raw) => {
        if (raw === '' || raw === null || raw === undefined) return null
        const n = Number(raw)
        return Number.isFinite(n) ? n : null
      },
      write: (value) => (value === null ? '' : String(value)),
    },
  })

  const selectableGroups = computed(() =>
    groups.value.filter((g) => !g.static && Number(g.id) !== 255),
  )

  function reconcileSelection() {
    const ids = new Set(groups.value.map((g) => g.id))
    if (selGroupId.value !== null && !ids.has(selGroupId.value)) {
      selGroupId.value = null
    }
    if (selGroupId.value === null && groups.value.length > 0) {
      selGroupId.value = groups.value[0]!.id
    }
  }

  async function load(): Promise<void> {
    const res = (await apiGet('/api/groups')) as Partial<GroupsResponse>
    groups.value = Array.isArray(res?.groups) ? (res.groups as Group[]) : []
    slots.value = res?.slots ?? Math.max(0, ...groups.value.map((g) => g.id)) + 1
    reserved.value = res?.reserved ?? []
    revision.value = res?.revision
    reconcileSelection()
  }

  function selectGroup(id: number | null): void {
    selGroupId.value = id
  }

  async function createGroup(name: string, devType = 0): Promise<number | null> {
    const res = await apiPost('/api/groups/create', { name, dev_type: devType })
    if (res?.ok) {
      await load()
      const id = Number(res.id)
      return Number.isFinite(id) ? id : null
    }
    return null
  }

  /** Both ways to change group numbers. The selection follows its group. */
  async function changeNumbers(path: string, body: object): Promise<GroupNumbersResponse> {
    const selected = selGroupId.value
    const res = (await apiPost(path, body)) as unknown as GroupNumbersResponse
    if (res?.ok && selected !== null) {
      selGroupId.value = res.mapping?.[String(selected)] ?? selected
    }
    // After a refusal too: most likely the list was out of date.
    await load()
    return res
  }

  /** Delete a group. Its number stays free, all others keep theirs. */
  async function deleteGroup(id: number): Promise<GroupNumbersResponse> {
    return changeNumbers('/api/groups/delete', { id, revision: revision.value })
  }

  /** Apply a draft of ``utils/groupLayout.ts``. ``from`` is the revision the
   *  draft was started with. */
  async function applyLayout(
    change: { order: Array<number | null>; delete: number[] },
    from: string | undefined,
    carrySceneReferences: boolean,
  ): Promise<GroupNumbersResponse> {
    return changeNumbers('/api/groups/resort', {
      order: change.order,
      delete: change.delete,
      revision: from,
      carry_scene_references: carrySceneReferences,
    })
  }

  async function renameGroup(id: number, name: string): Promise<{ ok: boolean; error?: string }> {
    const res = await apiPost('/api/groups/rename', { id, name })
    if (!res?.ok) {
      return { ok: false, error: typeof res?.error === 'string' ? res.error : 'Rename failed.' }
    }
    // Server broadcasts ``refresh groups`` SSE; the bus handler in
    // ``useRaceLinkEvents`` reloads the list. No defensive ``load()``
    // here — it would double-fetch ``/api/groups``.
    return { ok: true }
  }

  /** Move one or more groups (with all their members) to a different
   * network in a single TaskManager job.
   *
   * Server flips both each ``group.network_id`` and every member
   * device's ``device.network_id``. Offline members handled per
   * ``mode``:
   *   - ``block`` (default): HTTP 400 with ``detail.offline_macs``
   *     if any member is offline (the caller dialog offers
   *     skip/force).
   *   - ``skip``: metadata flip only for offline members; no wire
   *     push. Channel Scan recovers them later.
   *   - ``force``: try the wire push anyway (longer timeouts).
   *
   * Returns the raw API payload — typically ``{ok, task}`` on
   * success or ``{ok: false, error, detail}`` on rejection.
   *
   * Single-group migration = a list with one id; the backend
   * validates an empty list as 400. */
  async function setGroupsNetwork(
    groupIds: number[],
    targetNetworkId: string,
    mode: 'block' | 'skip' | 'force' = 'block',
  ) {
    return apiPost('/api/groups/migrate-network', {
      group_ids: groupIds,
      target_network_id: targetNetworkId,
      offline_mode: mode,
    })
  }

  return {
    groups,
    slots,
    reserved,
    revision,
    selGroupId,
    selectableGroups,
    load,
    selectGroup,
    createGroup,
    deleteGroup,
    applyLayout,
    renameGroup,
    setGroupsNetwork,
  }
})
