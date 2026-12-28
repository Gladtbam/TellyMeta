<script setup lang="ts">
import { Info } from '@lucide/vue'
import { ref, watch } from 'vue'
import { findInvalidControl } from '@/lib/form'
import { normalizeMediaName } from '@/lib/mediaName'
import AppSection from './AppSection.vue'
import BottomSheet from './BottomSheet.vue'
import MediaNameField from './MediaNameField.vue'

const props = defineProps<{
  title: string
  message: string
  submitLabel: string
  busyLabel: string
  busy: boolean
  /** 改名时传入现在的用户名。 */
  current?: string
  disabled?: boolean
}>()
const open = defineModel<boolean>({ required: true })
const emit = defineEmits<{ submit: [name: string] }>()

const name = ref('')
watch(open, (isOpen) => {
  if (isOpen) name.value = props.current ?? ''
})

const root = ref<HTMLFormElement | null>(null)
function submit() {
  if (props.busy || props.disabled) return
  const control = root.value && findInvalidControl(root.value)
  if (control) return control.focus()
  emit('submit', name.value)
}
</script>

<template>
  <BottomSheet v-model="open" :title="title">
    <form ref="root" class="stack" novalidate @submit.prevent="submit">
      <AppSection>
        <p class="notice notice--info"><Info :size="20" aria-hidden="true" />{{ message }}</p>
      </AppSection>
      <AppSection><MediaNameField v-model="name" /></AppSection>
    </form>
    <template #footer>
      <button
        type="button"
        class="button"
        :disabled="busy || disabled || normalizeMediaName(name) === current"
        @click="submit"
      >
        {{ busy ? busyLabel : submitLabel }}
      </button>
    </template>
  </BottomSheet>
</template>
