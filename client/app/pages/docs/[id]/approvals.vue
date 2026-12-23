<template>
  <div>
    <DocHeader :draft-name="draftName" :rfc-to-be="rfcToBe" />

    <DocTabs :current-tab="currentTab" :draft-name="draftName" />

    <div class="mx-auto max-w-7xl px-4 py-8 sm:px-6 lg:px-8">
      <BaseCard
        v-if="rfcToBe?.inFinalReview && (hasFinalReviewBlock || rfcToBe.rpcProcessing)"
        class="mt-6">
        <HeadlessSwitchGroup as="div" class="flex items-center gap-4">
          <HeadlessSwitch
            :model-value="rfcToBe.rpcProcessing ?? false"
            :disabled="rpcProcessingSaving"
            :class="[
              rfcToBe.rpcProcessing ? 'bg-sky-600' : 'bg-gray-300 dark:bg-gray-600',
              'relative inline-flex h-8 w-16 shrink-0 cursor-pointer rounded-full p-1 transition-colors disabled:cursor-wait disabled:opacity-50'
            ]"
            @update:model-value="setRpcProcessing">
            <span
              :class="[
                rfcToBe.rpcProcessing ? 'translate-x-8' : 'translate-x-0',
                'inline-block size-6 rounded-full bg-white shadow transition-transform'
              ]" />
          </HeadlessSwitch>
          <HeadlessSwitchLabel class="cursor-pointer text-xl font-bold">
            RPC Processing: {{ rfcToBe.rpcProcessing ? 'On' : 'Off' }}
          </HeadlessSwitchLabel>
        </HeadlessSwitchGroup>
        <p class="mt-2 text-sm text-gray-600 dark:text-gray-400">
          Turn on while the RPC works on input from authors or action holders. This time counts as
          RPC work time.
        </p>
      </BaseCard>

      <div class="lg:col-span-full mt-6">
        <DocumentFinalReviews :name="draftName" :rfc-number="rfcToBe?.rfcNumber" />
      </div>

      <div class="lg:col-span-full mt-6">
        <DocumentActionHolders :name="draftName" />
      </div>

      <ErrorAlert v-if="approvalLogsListError" title="Error loading approval logs">
        Approval logs: {{ approvalLogsListError }}
      </ErrorAlert>
      <div
        class="w-full mt-6 grid grid-cols-1 grid-rows-1 place-items-stretch gap-x-8 gap-y-8 lg:grid-cols-3">
        <BaseCard class="lg:col-span-full grid place-items-stretch">
          <template #header>
            <CardHeader title="Approval Logs (public)" />
          </template>
          <div v-if="rfcToBe && rfcToBe.id" class="flex flex-col items-center space-y-4">
            <RpcApprovalLogTextarea
              v-if="rfcToBe"
              :draft-name="draftName"
              :reload="approvalLogsListReload"
              class="w-4/5 min-w-100" />
            <DocumentApprovalLogs
              :draft-name="draftName"
              :rfc-to-be-id="rfcToBe.id"
              :is-loading="approvalLogsListPending"
              :error="approvalLogsListError"
              :comment-list="approvalLogsList"
              :reload="approvalLogsListReload"
              class="w-3/5 min-w-100" />
          </div>
        </BaseCard>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { useAsyncData } from '#app'
import { type DocTabId } from '~/utils/doc'
import { snackbarForErrors } from '~/utils/snackbar'

const route = useRoute()
const api = useApi()
const snackbar = useSnackbar()

// COMPUTED

const currentTab: DocTabId = 'approvals'

const draftName = computed(() => route.params.id?.toString() ?? '')

const {
  data: rfcToBe,
  error: rfcToBeError,
  status: rfcToBeStatus,
  refresh: rfcToBeRefresh
} = await useAsyncData(
  () => `draft-${draftName.value}`,
  () => api.documentsRetrieve({ draftName: draftName.value }),
  {
    server: false,
    lazy: true,
    deep: true // author editing relies on deep reactivity
  }
)

const {
  data: approvalLogsList,
  pending: approvalLogsListPending,
  error: approvalLogsListError,
  refresh: approvalLogsListReload
} = await useAsyncData(
  `approval-log-${draftName.value}`,
  () => api.documentsApprovalLogsList({ draftName: draftName.value }),
  { server: false, lazy: true }
)

const finalReviewBlockSlugs = ['final_approval_pending', 'actionholder_active']

const hasFinalReviewBlock = computed(
  () =>
    rfcToBe.value?.blockingReasons?.some(
      (br) => br.resolved == null && finalReviewBlockSlugs.includes(br.reason?.slug ?? '')
    ) ?? false
)

const rpcProcessingSaving = ref(false)

const setRpcProcessing = async (on: boolean) => {
  rpcProcessingSaving.value = true
  try {
    if (on) {
      await api.documentsRpcProcessingStart({ draftName: draftName.value })
    } else {
      await api.documentsRpcProcessingStop({ draftName: draftName.value })
    }
    await rfcToBeRefresh()
  } catch (e: unknown) {
    snackbarForErrors({ snackbar, error: e, defaultTitle: 'Failed to change RPC Processing' })
  } finally {
    rpcProcessingSaving.value = false
  }
}

useHeadSafe({ title: draftName.value })
</script>
