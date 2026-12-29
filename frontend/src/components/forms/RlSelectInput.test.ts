import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import RlSelectInput from './RlSelectInput.vue'

const options = [
  { value: '0', label: 'Solid', deterministic: true },
  { value: '122', label: 'Scrolling Text', hidden: true },
  { value: '149', label: 'Firenoise' },
]

const labels = (modelValue: string) =>
  mount(RlSelectInput, { props: { modelValue, options } })
    .findAll('option')
    .map((option) => option.text())

describe('RlSelectInput', () => {
  it('does not offer a hidden option', () => {
    expect(labels('0')).toEqual(['* Solid', 'Firenoise'])
  })

  it('still shows a hidden option that is selected already', () => {
    const wrapper = mount(RlSelectInput, { props: { modelValue: '122', options } })
    expect(labels('122')).toEqual(['* Solid', 'Scrolling Text', 'Firenoise'])
    expect(wrapper.find('select').element.value).toBe('122')
  })
})
