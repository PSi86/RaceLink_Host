// A step whose group was deleted: the 0 in its target is not "Unconfigured".

import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/client', () => ({
  apiPost: vi.fn(), apiGet: vi.fn(), apiPut: vi.fn(), apiDelete: vi.fn(),
}))

import type { Group, SceneTarget } from '@/api/types'
import { useGroupsStore } from '@/stores/groups'
import SceneTargetPicker from './SceneTargetPicker.vue'

const group = (id: number, name: string) => ({ id, name, static: false, network_id: null }) as unknown as Group

function picker(modelValue: SceneTarget) {
  return mount(SceneTargetPicker, {
    props: { modelValue },
    global: { stubs: { MultiGroupPickerDialog: { name: 'Multi', props: ['modelValue'], template: '<i />' } } },
  })
}

describe('a target with a deleted group', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    useGroupsStore().groups = [group(0, 'Unconfigured'), group(1, 'Gate 1')]
  })

  it('says so instead of showing "Unconfigured"', () => {
    const w = picker({ kind: 'groups', value: [0], deleted: true })
    expect(w.text()).toContain('The group was deleted, this step sends nothing.')
    expect(w.find('select').element.value).toBe('')
  })

  it('shows "Unconfigured" where it was chosen', () => {
    const w = picker({ kind: 'groups', value: [0] })
    expect(w.text()).not.toContain('deleted')
    expect(w.find('select').element.value).toBe('0')
  })

  it('names the groups that are left', () => {
    const w = picker({ kind: 'groups', value: [0, 1], deleted: true })
    expect(w.text()).toContain('Another group chosen here was deleted.')
    expect(w.find('select').element.value).toBe('1')
    expect(w.text()).not.toContain('more group')
  })

  it('drops the note with a new choice', async () => {
    const w = picker({ kind: 'groups', value: [0], deleted: true })
    await w.find('select').setValue('1')
    expect(w.emitted('update:modelValue')).toEqual([[{ kind: 'groups', value: [1] }]])
  })

  it('does not become "all" when nothing is chosen in the list', () => {
    const w = picker({ kind: 'groups', value: [0], deleted: true })
    w.findComponent({ name: 'Multi' }).vm.$emit('update:modelValue', [])
    expect(w.emitted('update:modelValue')).toBeUndefined()
  })
})
