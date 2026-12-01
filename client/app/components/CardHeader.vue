<template>
  <header class="border-b border-gray-200 px-4 py-5 sm:px-6">
    <div
      :class="[
        description || $slots.description ? '-mt-4' : '-mt-2',
        '-ml-4 flex flex-wrap items-center justify-between sm:flex-nowrap'
      ]">
      <div :class="[description || $slots.description ? 'mt-4' : 'mt-2', 'ml-4']">
        <h3
          class="text-base font-semibold leading-6 text-gray-900 dark:text-gray-200 flex items-center gap-2">
          {{ title }}
          <slot name="titleSuffix" />
        </h3>
        <p
          v-if="description || $slots.description"
          class="mt-1 text-sm text-gray-500 dark:text-gray-300">
          <slot name="description">{{ description }}</slot>
        </p>
      </div>
      <div v-if="$slots['actions']" class="ml-4 mt-4 flex-shrink-0">
        <slot name="actions" />
      </div>
    </div>
  </header>
</template>

<script setup lang="ts">
defineProps<{
  title: string
  description?: string
}>()
</script>
