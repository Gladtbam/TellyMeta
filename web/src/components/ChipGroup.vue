<script setup lang="ts" generic="T extends string | number">
defineProps<{ label: string; options: { value: T; label: string }[] }>()
const model = defineModel<T[]>({ required: true })
</script>

<template>
  <fieldset class="field chips">
    <legend class="field__label">{{ label }}</legend>
    <div class="chips__list">
      <label v-for="option in options" :key="option.value" class="chip">
        <input v-model="model" class="sr-only" type="checkbox" :value="option.value" />
        <span>{{ option.label }}</span>
      </label>
    </div>
  </fieldset>
</template>

<style scoped>
.chips {
  min-width: 0;
  margin: 0;
  border: 0;
}

/* 单元格分隔线由父级提供 */
.section__card > .chips:not(:first-child) {
  border-top: 1px solid var(--line);
}

/* legend 默认骑在边框线上，改为浮动后按普通标题排列 */
.chips .field__label {
  float: left;
  width: 100%;
  padding: 0;
}

.chips__list {
  clear: both;
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.chip {
  position: relative;
  cursor: pointer;
}

.chip span {
  display: block;
  padding: 7px 13px;
  border: 1px solid var(--fill-strong);
  border-radius: 999px;
  color: var(--muted);
  font-size: 0.875rem;
}

.chip input:checked + span {
  border-color: var(--accent);
  background: var(--accent);
  color: var(--on-accent);
}

.chip input:focus-visible + span {
  outline: 2px solid var(--link);
  outline-offset: 2px;
}
</style>
