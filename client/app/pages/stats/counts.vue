<template>
  <div>
    <StatsTabs current-tab="counts" />

    <div class="mx-auto max-w-7xl px-4 py-8 sm:px-6 lg:px-8">
      <ErrorAlert v-if="statsError" title="Error loading queue counts">
        Queue counts: {{ statsError }}
      </ErrorAlert>

      <BaseCard class="w-full grid place-items-stretch">
        <div class="flex flex-wrap items-center justify-between gap-3">
          <h3 class="text-base font-semibold leading-7">
            Document counts across the queue
            <Icon
              v-show="statsStatus === 'pending'"
              name="ei:spinner-3"
              size="1.5em"
              class="animate-spin" />
          </h3>
          <!-- Period / range: deferred (the query can run long) — takes effect on Apply. -->
          <div class="flex flex-wrap items-center gap-2 text-sm">
            <label class="flex items-center gap-1">
              <span class="opacity-70">Period</span>
              <select
                v-model="pendingPeriod"
                class="rounded-md border border-gray-300 dark:border-neutral-600 bg-white dark:bg-neutral-800 py-1 pl-2 pr-8">
                <option v-for="p in PERIOD_OPTIONS" :key="p.value" :value="p.value">
                  {{ p.label }}
                </option>
              </select>
            </label>
            <label class="flex items-center gap-1">
              <span class="opacity-70">Last</span>
              <input
                v-model.number="pendingCount"
                type="number"
                min="1"
                max="52"
                class="w-16 rounded-md border border-gray-300 dark:border-neutral-600 bg-white dark:bg-neutral-800 px-2 py-1"
                @keyup.enter="apply"
                @blur="pendingCount = clampCount(pendingCount)" />
            </label>
            <button
              type="button"
              class="rounded-md px-3 py-1 font-medium text-white bg-violet-600 hover:bg-violet-700 disabled:opacity-40 disabled:cursor-not-allowed"
              :disabled="!isDirty || statsStatus === 'pending'"
              @click="apply">
              Apply
            </button>
          </div>
        </div>

        <p class="mt-1 text-xs opacity-60">
          Counts of documents and pages moving through the queue each period. Page counts are summed
          over the documents involved.
          <template v-if="appliedPeriod === StatsQueuePeriodEnum.Ietf">{{
            IETF_BIN_NOTE
          }}</template>
        </p>

        <div v-if="periods.length === 0" class="mt-4 px-3 py-3 text-center text-sm opacity-60">
          No data.
        </div>
        <!-- Transposed: periods are columns, metrics are rows. -->
        <div v-else class="mt-4 w-full overflow-x-auto">
          <table
            class="w-full text-sm divide-y divide-gray-300 dark:divide-neutral-700 whitespace-nowrap">
            <thead class="bg-gray-50 dark:bg-neutral-800">
              <tr>
                <th scope="col" class="py-2 pl-4 pr-3 text-left font-semibold">Period</th>
                <th
                  v-for="p in periods"
                  :key="p.label"
                  scope="col"
                  class="px-3 py-2 text-right font-semibold">
                  <div>{{ p.label }}</div>
                  <div v-if="showWeekRange" class="text-xs font-normal opacity-60">
                    {{ formatWeekRange(p.start, p.end) }}
                  </div>
                  <div
                    v-if="p.legacyIncluded"
                    class="text-xs font-normal text-violet-500"
                    title="Includes pre-transition labeled states">
                    legacy
                  </div>
                </th>
              </tr>
            </thead>
            <tbody class="divide-y divide-gray-200 dark:divide-neutral-800">
              <tr class="bg-gray-50 dark:bg-neutral-800">
                <th :colspan="periods.length + 1" class="py-2 pl-4 pr-3 text-left font-semibold">
                  Doc counts
                </th>
              </tr>
              <tr v-for="(row, i) in docCountRows" :key="`doc-${i}`">
                <th
                  scope="row"
                  class="py-2 pl-6 pr-3 text-left font-normal"
                  :class="row.divider ? dividerClass : ''">
                  {{ row.label }}
                  <span v-if="row.note" class="block whitespace-normal text-xs opacity-60">{{
                    row.note
                  }}</span>
                </th>
                <td
                  v-for="p in periods"
                  :key="p.label"
                  class="px-3 py-2 text-right tabular-nums"
                  :class="row.divider ? dividerClass : ''">
                  {{ cell(row, p) }}
                </td>
              </tr>
              <tr
                class="border-t-4 border-gray-300 dark:border-neutral-600 bg-gray-50 dark:bg-neutral-800">
                <th :colspan="periods.length + 1" class="py-2 pl-4 pr-3 text-left font-semibold">
                  Page counts
                </th>
              </tr>
              <tr v-for="(row, i) in pageCountRows" :key="`page-${i}`">
                <th
                  scope="row"
                  class="py-2 pl-6 pr-3 text-left font-normal"
                  :class="row.divider ? dividerClass : ''">
                  {{ row.label }}
                  <span v-if="row.note" class="block whitespace-normal text-xs opacity-60">{{
                    row.note
                  }}</span>
                </th>
                <td
                  v-for="p in periods"
                  :key="p.label"
                  class="px-3 py-2 text-right tabular-nums"
                  :class="row.divider ? dividerClass : ''">
                  {{ cell(row, p) }}
                </td>
              </tr>
              <tr
                class="border-t-4 border-gray-300 dark:border-neutral-600 bg-gray-50 dark:bg-neutral-800">
                <th :colspan="periods.length + 1" class="py-2 pl-4 pr-3 text-left font-semibold">
                  Clusters and labels
                </th>
              </tr>
              <tr>
                <th scope="row" class="py-2 pl-6 pr-3 text-left font-normal">
                  Docs in queue at end of period
                </th>
                <td v-for="p in periods" :key="p.label" class="px-3 py-2 text-right tabular-nums">
                  {{ int(p.docsInQueueEnd) }}
                </td>
              </tr>
              <tr v-for="row in shareRows" :key="`share-${row.label}`">
                <th scope="row" class="py-2 pl-6 pr-3 text-left font-normal">
                  {{ row.label }}
                </th>
                <td v-for="p in periods" :key="p.label" class="px-3 py-2 text-right tabular-nums">
                  {{ share(row.get(p), p.docsInQueueEnd) }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </BaseCard>
    </div>
  </div>
</template>

<script setup lang="ts">
import {
  StatsQueuePeriodEnum,
  type QueueCountStatPeriod,
  type QueueCountStats
} from '~/purple_client'
import { IETF_BIN_NOTE, formatWeekRange, isWeekLabel } from '~/utils/statsViz'

const api = useApi()

const PERIOD_OPTIONS = [
  { value: StatsQueuePeriodEnum.Week, label: 'Weeks' },
  { value: StatsQueuePeriodEnum.Month, label: 'Months' },
  { value: StatsQueuePeriodEnum.Quarter, label: 'Quarters' },
  { value: StatsQueuePeriodEnum.Year, label: 'Years' },
  { value: StatsQueuePeriodEnum.Ietf, label: 'IETF meetings' }
]

// Deferred period/count controls (shared across the stats tabs).
const { pendingPeriod, pendingCount, appliedPeriod, appliedCount, isDirty, apply, clampCount } =
  useDeferredPeriodControls(StatsQueuePeriodEnum.Month, 6)

const {
  data: stats,
  error: statsError,
  status: statsStatus
} = await useAsyncData(
  'stats-queue-counts',
  () => api.statsQueueCounts({ period: appliedPeriod.value, count: appliedCount.value }),
  {
    server: false,
    lazy: true,
    watch: [appliedPeriod, appliedCount],
    default: () => ({ periods: [] }) as QueueCountStats
  }
)

const periods = computed(() => stats.value?.periods ?? [])

// Show the covered date range beneath terse week labels, keyed off the
// displayed data (shared helpers in statsViz).
const showWeekRange = computed(() => isWeekLabel(periods.value[0]?.label))

// Heavier line under a row, to offset the group above from what follows.
const dividerClass = 'border-b-2 border-gray-500 dark:border-neutral-400'

const int = (n: number) => n.toLocaleString()
const pct = (n: number) => `${n}%`
const weeks = (n: number) => `${n.toFixed(1)} wk`

type MetricRow = {
  label: string
  note?: string // long qualifier, folded onto its own line
  divider?: boolean // heavier bottom border, to offset the rows above
  get: (p: QueueCountStatPeriod) => number | null
  format: (n: number) => string
}

// An average over no docs is null: shown as a dash rather than as zero.
const cell = (row: MetricRow, p: QueueCountStatPeriod) => {
  const value = row.get(p)
  return value === null ? '—' : row.format(value)
}

const docCountRows: MetricRow[] = [
  { label: 'Docs in queue at start', get: (p) => p.docsAtStart, format: int },
  { label: 'Docs entered', get: (p) => p.docsEntered, format: int },
  { label: 'RFCs published', divider: true, get: (p) => p.rfcsPublished, format: int },
  { label: 'Docs blocked entire period', get: (p) => p.docsBlockedEntire, format: int },
  {
    label: 'Docs entering with missing references',
    get: (p) => p.docsEnteredMissingRef,
    format: int
  },
  { label: 'Avg % time blocked', note: '(all docs)', get: (p) => p.avgPctBlockedAll, format: pct },
  {
    label: 'Avg % time blocked',
    note: '(docs not blocked at any point in period)',
    divider: true,
    get: (p) => p.avgPctBlocked,
    format: pct
  },
  {
    label: 'Avg time in progress before final review',
    note: '(unblocked time, docs entering final review in period)',
    get: (p) => p.avgWeeksToFinalReview,
    format: weeks
  },
  {
    label: 'Avg time in final review',
    note: '(incl. blocked time, docs completing final review in period)',
    get: (p) => p.avgWeeksInFinalReview,
    format: weeks
  },
  {
    label: 'Avg time in queue',
    note: '(RFCs published in period)',
    get: (p) => p.avgWeeksInQueue,
    format: weeks
  }
]

const pageCountRows: MetricRow[] = [
  { label: 'Pages at start', get: (p) => p.pagesAtStart, format: int },
  { label: 'Pages entered', get: (p) => p.pagesEntered, format: int },
  { label: 'Pages published', divider: true, get: (p) => p.pagesPublished, format: int },
  { label: 'Pages gone to edit', get: (p) => p.pagesToEdit, format: int },
  { label: 'Pages blocked at end of period', get: (p) => p.pagesBlockedEnd, format: int },
  { label: 'Pages in progress at end of period', get: (p) => p.pagesInProgressEnd, format: int }
]

type ShareRow = {
  label: string
  get: (p: QueueCountStatPeriod) => number
}

// Share of the docs in the queue at the end of the period.
const share = (n: number, total: number) =>
  total ? `${int(n)} (${Math.round((n / total) * 100)}%)` : '—'

// Labels with no docs in any shown period are left out.
const shareRows = computed<ShareRow[]>(() => {
  const slugs = [...new Set(periods.value.flatMap((p) => p.labelCounts.map((lc) => lc.slug)))]
  const labelRows = slugs
    .map((slug) => ({
      label: slug,
      get: (p: QueueCountStatPeriod) => p.labelCounts.find((lc) => lc.slug === slug)?.count ?? 0
    }))
    .filter((row) => periods.value.some((p) => row.get(p) > 0))
  return [{ label: 'In a cluster', get: (p) => p.docsInCluster }, ...labelRows]
})

useHeadSafe({ title: 'Queue counts' })
</script>
