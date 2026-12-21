<template>
  <div class="share-bar">
    <p class="text-sm text-gray-900 dark:text-neutral-200">
      <span class="text-2xl font-semibold tabular-nums">{{ formatPct(mineTotal) }}</span>
      <span class="ml-1 text-gray-500 dark:text-neutral-400">{{ caption }}</span>
    </p>
    <div
      class="mt-2 flex h-2 w-full gap-0.5 overflow-hidden rounded"
      role="img"
      :aria-label="ariaLabel">
      <div
        v-for="part in segments"
        :key="part.key"
        class="h-full first:rounded-l last:rounded-r"
        :style="{ width: `${(part.value / total) * 100}%`, background: part.color }"
        :title="`${part.name}: ${part.value} (${formatPct(part.value)})`" />
    </div>
    <ul class="mt-3 space-y-1 text-sm">
      <li v-for="part in rows" :key="part.key" class="flex items-center gap-2">
        <span class="h-2.5 w-2.5 shrink-0 rounded-sm" :style="{ background: part.color }" />
        <span class="flex-1 text-gray-700 dark:text-neutral-300">{{ part.name }}</span>
        <span class="tabular-nums text-gray-900 dark:text-neutral-200">{{ part.value }}</span>
        <span class="w-14 text-right tabular-nums text-gray-500 dark:text-neutral-400">
          {{ formatPct(part.value) }}
        </span>
      </li>
    </ul>
  </div>
</template>

<script setup lang="ts">
export type SharePart = { key: string; name: string; value: number }

const props = defineProps<{
  parts: SharePart[]
  total: number
  caption: string
  otherName: string
}>()

const SERIES = ['var(--share-1)', 'var(--share-2)', 'var(--share-3)']

const mineTotal = computed(() => props.parts.reduce((sum, p) => sum + p.value, 0))

const rows = computed(() => [
  ...props.parts.map((p, i) => ({ ...p, color: SERIES[i] })),
  {
    key: 'other',
    name: props.otherName,
    value: Math.max(0, props.total - mineTotal.value),
    color: 'var(--share-other)'
  }
])

const segments = computed(() => (props.total > 0 ? rows.value.filter((p) => p.value > 0) : []))

const ariaLabel = computed(() =>
  rows.value.map((p) => `${p.name} ${p.value} (${formatPct(p.value)})`).join(', ')
)

function formatPct(value: number): string {
  return props.total > 0 ? `${((value / props.total) * 100).toFixed(1)}%` : '–'
}
</script>

<style scoped>
.share-bar {
  --share-1: #257de0;
  --share-2: #f47230;
  --share-3: #00b894;
  --share-other: #e5e7eb;
}
.dark .share-bar {
  --share-1: #338ced;
  --share-2: #e76624;
  --share-3: #00a888;
  --share-other: #404040;
}
</style>
