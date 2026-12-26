<script setup lang="ts">
import { ref, watch } from 'vue'
import { useFieldError } from '@/lib/fieldError'

/** 默认显示指南的数值，可以直接改；清空或改回相同的数值时恢复为跟随指南（值为 null）。 */
const props = defineProps<{ guide: number; min: number; max: number }>()
defineOptions({ inheritAttrs: false })
const model = defineModel<number | null>({ required: true })
const { error, onInvalid, clearError } = useFieldError()

const actual = () => model.value ?? props.guide
const text = ref(String(actual()))
watch([model, () => props.guide], () => {
  if (text.value !== '' && Number(text.value) !== actual()) text.value = String(actual())
})

function onInput(event: Event) {
  clearError()
  const input = event.target as HTMLInputElement
  text.value = input.value
  if (!Number.isNaN(input.valueAsNumber)) {
    model.value = input.valueAsNumber === props.guide ? null : input.valueAsNumber
  }
}
function onChange(event: Event) {
  if ((event.target as HTMLInputElement).value !== '') return
  model.value = null
  text.value = String(props.guide)
}
</script>

<template>
  <span class="guide-number">
    <input
      v-bind="$attrs"
      class="input guide-number__input"
      :class="{ 'is-invalid': error, 'is-custom': model !== null, 'is-negative': actual() < 0 }"
      type="number"
      :inputmode="min < 0 ? undefined : 'numeric'"
      :value="text"
      :min="min"
      :max="max"
      step="1"
      required
      :aria-invalid="Boolean(error)"
      @input="onInput"
      @change="onChange"
      @invalid="onInvalid"
    />
    <span v-if="error" class="field__error guide-number__error" role="alert">{{ error }}</span>
  </span>
</template>

<style scoped>
.guide-number {
  display: grid;
  flex: none;
  justify-items: end;
}

.guide-number__input {
  width: 6.25rem;
  padding-inline: 10px;
  text-align: right;
  font-variant-numeric: tabular-nums;
  appearance: textfield;
}

.guide-number__input::-webkit-inner-spin-button {
  appearance: none;
}

.guide-number__input.is-negative {
  color: var(--danger);
}

.guide-number__input.is-custom {
  border-color: var(--link);
  font-weight: 600;
}

.guide-number__error {
  margin: 4px 0 0;
}
</style>
