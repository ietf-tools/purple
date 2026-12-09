<template>
  <BaseCard class="w-full">
    <div class="flex items-center justify-between">
      <h2 class="text-lg font-semibold">
        Notes
        <Icon v-show="status === 'pending'" name="ei:spinner-3" size="1.5em" class="animate-spin" />
      </h2>
      <div class="flex gap-2">
        <template v-if="isEditing">
          <BaseButton btn-type="cancel" size="xs" :disabled="isSaving" @click="cancelEdit">
            Cancel
          </BaseButton>
          <BaseButton btn-type="default" size="xs" :disabled="isSaving" @click="save">
            Save
            <Icon v-if="isSaving" name="ei:spinner-3" size="1rem" class="animate-spin align-sub" />
          </BaseButton>
        </template>
        <BaseButton v-else btn-type="outline" size="xs" :disabled="!note" @click="startEdit">
          <Icon name="uil:pen" class="mr-1" />
          Edit
        </BaseButton>
      </div>
    </div>

    <p v-if="status === 'error'" class="mt-4 text-sm text-red-500">Failed to load notes.</p>

    <p v-if="note?.updatedAt" class="mt-1 text-xs text-gray-500">
      Last edited {{ updatedAgo }}
      <template v-if="note.updatedBy">by {{ note.updatedBy.name }}</template>
    </p>

    <textarea
      v-if="isEditing"
      v-model="draftText"
      rows="8"
      aria-label="Cluster notes"
      class="mt-4 block w-full rounded border border-gray-300 bg-white px-3 py-2 text-sm text-black focus:outline-none focus:ring-2 focus:ring-blue-500 dark:bg-black dark:text-white" />
    <LinkifiedText
      v-else-if="note?.text"
      :text="note.text"
      class="mt-4 whitespace-pre-wrap text-sm leading-6" />
    <p v-else-if="note" class="mt-4 text-sm italic text-gray-500">No notes yet.</p>
  </BaseCard>
</template>

<script setup lang="ts">
import { DateTime } from 'luxon'
import { snackbarForErrors } from '~/utils/snackbar'

type Props = {
  clusterNumber: number
}

const props = defineProps<Props>()

const api = useApi()
const snackbar = useSnackbar()

const { data: note, status } = await useAsyncData(
  () => `cluster-note-${props.clusterNumber}`,
  () => api.clustersNoteRetrieve({ number: props.clusterNumber }),
  { server: false, lazy: true }
)

const isEditing = ref(false)
const isSaving = ref(false)
const draftText = ref('')

const updatedAgo = computed(() =>
  note.value?.updatedAt ? DateTime.fromJSDate(note.value.updatedAt).toRelative() : null
)

const startEdit = () => {
  draftText.value = note.value?.text ?? ''
  isEditing.value = true
}

const cancelEdit = () => {
  isEditing.value = false
}

const save = async () => {
  isSaving.value = true
  try {
    note.value = await api.clustersNoteUpdate({
      number: props.clusterNumber,
      clusterNoteRequest: { text: draftText.value }
    })
    isEditing.value = false
    snackbar.add({ type: 'success', title: 'Cluster notes saved', text: '' })
  } catch (error: unknown) {
    snackbarForErrors({ snackbar, error, defaultTitle: 'Failed to save cluster notes' })
  }
  isSaving.value = false
}
</script>
