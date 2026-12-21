<template>
  <div>
    <div class="mt-4 flex flex-wrap items-center gap-2 text-sm">
      <label class="flex items-center gap-1">
        <span class="opacity-70">Period</span>
        <select
          v-model="preset"
          class="rounded-md border border-gray-300 dark:border-neutral-600 bg-white dark:bg-neutral-800 py-1 pl-2 pr-8">
          <option v-for="p in PRESETS" :key="p.value" :value="p.value">{{ p.label }}</option>
        </select>
      </label>
      <template v-if="preset === 'custom'">
        <label class="flex items-center gap-1">
          <span class="opacity-70">From</span>
          <input
            v-model="customStart"
            type="date"
            class="rounded-md border border-gray-300 dark:border-neutral-600 bg-white dark:bg-neutral-800 px-2 py-1" />
        </label>
        <label class="flex items-center gap-1">
          <span class="opacity-70">To</span>
          <input
            v-model="customEnd"
            type="date"
            class="rounded-md border border-gray-300 dark:border-neutral-600 bg-white dark:bg-neutral-800 px-2 py-1" />
        </label>
      </template>
      <Icon v-if="status === 'pending'" name="ei:spinner-3" size="1.5em" class="animate-spin" />
    </div>

    <p v-if="status === 'error'" class="mt-4 text-sm text-red-600">
      {{ error?.message ?? 'Could not load statistics.' }}
    </p>

    <template v-else-if="stats">
      <p class="mt-4 text-sm text-gray-500 dark:text-neutral-400">
        Documents and pages completed, by role. All roles except Enqueuer count documents published
        in the selected period; Enqueuer counts assignments completed in the selected period.
        Combined Editor means the same person did the first and the second edit.
      </p>

      <table class="mt-3 w-full max-w-2xl text-sm">
        <thead>
          <tr class="border-b border-gray-300 dark:border-neutral-600 text-left">
            <th class="py-2 font-semibold">Role</th>
            <th class="py-2 text-right font-semibold">Documents</th>
            <th class="py-2 text-right font-semibold">Pages</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="role in stats.roles"
            :key="role.key"
            :class="[
              'border-b border-gray-200 dark:border-neutral-700',
              role.key === 'editor_total' ? 'bg-gray-50 dark:bg-neutral-800 font-semibold' : ''
            ]">
            <td class="py-2">{{ role.name }}</td>
            <td class="py-2 text-right tabular-nums">{{ role.documents }}</td>
            <td class="py-2 text-right tabular-nums">{{ role.pages }}</td>
          </tr>
        </tbody>
      </table>

      <h3 class="mt-6 text-sm font-semibold text-gray-900 dark:text-neutral-200">
        Labels &amp; Clusters
      </h3>
      <p class="text-sm text-gray-500 dark:text-neutral-400">
        Across {{ stats.uniqueDocuments }} unique documents ({{ stats.uniquePublished }} published,
        {{ stats.uniqueEnqueued }} enqueued in the selected period).
        {{ stats.clusteredDocuments }} of them are in a cluster.
      </p>
      <table v-if="stats.labels.length" class="mt-2 w-full max-w-md text-sm">
        <thead>
          <tr class="border-b border-gray-300 dark:border-neutral-600 text-left">
            <th class="py-2 font-semibold">Label</th>
            <th class="py-2 text-right font-semibold">Documents</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="label in stats.labels"
            :key="label.slug"
            class="border-b border-gray-200 dark:border-neutral-700">
            <td class="py-2">{{ label.text }}</td>
            <td class="py-2 text-right tabular-nums">{{ label.documents }}</td>
          </tr>
        </tbody>
      </table>
      <p v-else class="mt-2 text-sm text-gray-500 dark:text-neutral-400">No labels.</p>

      <template v-if="editorParts('documents').some((p) => p.value > 0)">
        <h3 class="mt-6 text-sm font-semibold text-gray-900 dark:text-neutral-200">
          Share of Documents Published
        </h3>
        <p class="text-sm text-gray-500 dark:text-neutral-400">
          Of the {{ stats.editorShare.totalDocuments }} documents ({{
            stats.editorShare.totalPages
          }}
          pages) published in the selected period with a first or second edit in Purple, the share
          as First, Second, or Combined Editor.
        </p>
        <div class="mt-3 grid max-w-4xl gap-6 sm:grid-cols-2">
          <ShareBar
            :parts="editorParts('documents')"
            :total="stats.editorShare.totalDocuments"
            caption="of documents"
            other-name="Other editors" />
          <ShareBar
            :parts="editorParts('pages')"
            :total="stats.editorShare.totalPages"
            caption="of pages"
            other-name="Other editors" />
        </div>
      </template>

      <template v-for="share in stats.roleShares" :key="share.key">
        <h3 class="mt-6 text-sm font-semibold text-gray-900 dark:text-neutral-200">
          {{ share.name }} Share
        </h3>
        <p class="text-sm text-gray-500 dark:text-neutral-400">
          <template v-if="share.key === 'enqueuer'">
            Of the {{ share.totalDocuments }} documents enqueued in the selected period, the share
            enqueued by this person.
          </template>
          <template v-else>
            Of the {{ share.totalDocuments }} documents published in the selected period with a
            completed {{ share.name }} assignment in Purple, the share done by this person.
          </template>
        </p>
        <div class="mt-3 grid max-w-4xl gap-6 sm:grid-cols-2">
          <ShareBar
            :parts="[{ key: share.key, name: `As ${share.name}`, value: share.documents }]"
            :total="share.totalDocuments"
            caption="of documents"
            :other-name="`Others as ${share.name}`" />
          <ShareBar
            :parts="[{ key: share.key, name: `As ${share.name}`, value: share.pages }]"
            :total="share.totalPages"
            caption="of pages"
            :other-name="`Others as ${share.name}`" />
        </div>
      </template>
    </template>
  </div>
</template>

<script setup lang="ts">
import { DateTime } from 'luxon'
import type { SharePart } from './ShareBar.vue'

const props = defineProps<{ personId: number }>()

const api = useApi()

const PRESETS = [
  { value: 'this-year', label: 'This year' },
  { value: 'last-year', label: 'Last year' },
  { value: 'all', label: 'All time' },
  { value: 'custom', label: 'Custom' }
] as const
type Preset = (typeof PRESETS)[number]['value']

const preset = ref<Preset>('this-year')
const thisYear = DateTime.utc().year
const customStart = ref(`${thisYear}-01-01`)
const customEnd = ref(DateTime.utc().toISODate() ?? '')

const range = computed((): { start?: string; end?: string } => {
  switch (preset.value) {
    case 'this-year':
      return { start: `${thisYear}-01-01`, end: `${thisYear}-12-31` }
    case 'last-year':
      return { start: `${thisYear - 1}-01-01`, end: `${thisYear - 1}-12-31` }
    case 'custom':
      return { start: customStart.value || undefined, end: customEnd.value || undefined }
    default:
      return {}
  }
})

const {
  data: stats,
  status,
  error
} = await useAsyncData(
  () => `person-stats-${props.personId}-${range.value.start}-${range.value.end}`,
  () =>
    api.rpcPersonStats({
      id: props.personId,
      start: range.value.start ? new Date(range.value.start) : undefined,
      end: range.value.end ? new Date(range.value.end) : undefined
    }),
  { server: false, lazy: true, watch: [range] }
)

function editorParts(field: 'documents' | 'pages'): SharePart[] {
  return (stats.value?.editorShare.parts ?? []).map((p) => ({
    key: p.key,
    name: p.name,
    value: p[field]
  }))
}
</script>
