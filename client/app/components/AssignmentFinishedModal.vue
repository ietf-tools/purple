<template>
  <div class="h-full flex flex-col bg-white text-black dark:bg-black dark:text-white">
    <div class="flex flex-row justify-between border-b border-gray-300">
      <h1 class="text-xl font-bold pt-4 px-4 py-3">
        Manage Assignments of
        <span class="mt-1 text-xl font-semibold leading-6">
          {{ props.rfcToBe.name }}
        </span>
      </h1>
      <div class="m-2 flex items-center gap-2">
        <BaseButton
          btnType="default"
          class="flex items-center disabled:opacity-60 disabled:cursor-not-allowed"
          :disabled="isBlocked"
          :title="blockedTitle"
          @click="openAssignmentModal()">
          <span>Assign…</span>
          <span v-if="isLoadingAssignmentModal" class="w-3">
            <Icon name="ei:spinner-3" size="1rem" class="animate-spin" />
          </span>
        </BaseButton>
        <BaseButton btnType="cancel" class="flex items-center" @click="closeOverlayModal">
          <Icon name="uil:times" class="h-5 w-5" aria-hidden="true" />
        </BaseButton>
      </div>
    </div>
    <div class="flex-1 overflow-y-scroll px-4 pt-4 pb-7">
      <ul class="flex flex-col gap-4">
        <li
          v-if="assignments.length > 0"
          v-for="([role, assignments], assignmentIndex) in assignmentsByRoles"
          :key="role"
          class="w-full flex mx-1 flex-row gap-4 items-start">
          <div class="w-[15em] shrink-0 flex flex-col items-start gap-2">
            <BaseBadge :label="roleName(role)" size="xl"></BaseBadge>
            <BaseButton
              v-if="role !== 'blocked' && assignments.some(isOpen)"
              btnType="outline"
              size="xs"
              class="disabled:opacity-60 disabled:cursor-not-allowed"
              :disabled="isBlocked"
              :title="blockedTitle"
              @click="openAssignmentModal(role)">
              Change
            </BaseButton>
          </div>
          <ul class="flex-1 min-w-0">
            <AssignmentFinishedModalPerson
              v-for="assignment in assignments"
              :assignment="assignment"
              :on-success="props.onSuccess"
              :person-name="getPersonNameById(assignment.person)" />
          </ul>
        </li>
        <li v-else class="italic">(no assignments)</li>
      </ul>
    </div>
  </div>
</template>

<script setup lang="ts">
import { BaseButton, AssignmentModal } from '#components'
import type { Assignment, RpcPerson } from '~/purple_client'
import { StateEnum } from '~/purple_client'
import { overlayModalKey } from '~/providers/providerKeys'
import { groupBy } from 'es-toolkit/array'
import { assignmentRoleOrder } from '~/utils/sort'
import {
  calculatePeopleWorkload,
  currentAssignments,
  type AssignmentMessageProps
} from '~/utils/queue'

type Props = {
  rfcToBe: CookedDraft
  assignments: Assignment[]
  people: RpcPerson[]
  onSuccess: () => void
}
const props = defineProps<Props>()

const api = useApi()
const { roleName } = useRoleName()

// A blocked doc's work assignments are closed and held by an active (in_progress)
// 'blocked' assignment, so changing them would create an inconsistent state.
const isBlocked = computed(() =>
  props.assignments.some((a) => a.role === 'blocked' && a.state === StateEnum.InProgress)
)
const isOpen = (assignment: Assignment) =>
  assignment.state === StateEnum.Assigned || assignment.state === StateEnum.InProgress

const blockedTitle = computed(() =>
  isBlocked.value
    ? 'This document is blocked — resolve the block before changing assignments.'
    : undefined
)

const assignmentsByRolesObj = groupBy(props.assignments, (assignment) => assignment.role)

const assignmentsByRoles = ref(
  Object.entries(assignmentsByRolesObj).sort(([keyA], [keyB]) => {
    const a = assignmentRoleOrder.indexOf(keyA as (typeof assignmentRoleOrder)[number])
    const b = assignmentRoleOrder.indexOf(keyB as (typeof assignmentRoleOrder)[number])
    return (a === -1 ? Infinity : a) - (b === -1 ? Infinity : b)
  })
)

const getPersonNameById = (personId?: number | null): string => {
  if (personId === undefined || personId === null) return '(System)'
  const person = props.people.find((person) => person.id === personId)
  return person?.name ?? 'Unknown'
}

const overlayModalKeyInjection = inject(overlayModalKey)

if (!overlayModalKeyInjection) {
  throw Error('Expected injection of overlayModalKey')
}

const { openOverlayModal, closeOverlayModal } = overlayModalKeyInjection

const isLoadingAssignmentModal = ref(false)

const roleOrderIndex = (slug: string) =>
  assignmentRoleOrder.indexOf(slug as (typeof assignmentRoleOrder)[number])

// Opens the assignment picker on `role`, else on the draft's next pending activity,
// else on the latest role in pipeline order that someone currently holds.
const openAssignmentModal = async (role?: Assignment['role']) => {
  const rfcToBeId = props.rfcToBe.id
  if (rfcToBeId === undefined || isBlocked.value) return

  isLoadingAssignmentModal.value = true
  try {
    const [clusters, queueItems] = await Promise.all([api.clustersList(), api.queueList()])

    const pending = [...(props.rfcToBe.pendingActivities ?? [])].sort(
      (a, b) => roleOrderIndex(a.slug) - roleOrderIndex(b.slug)
    )
    const latestOpenRole = props.assignments
      .filter((assignment) => isOpen(assignment) && roleOrderIndex(assignment.role) !== -1)
      .sort((a, b) => roleOrderIndex(b.role) - roleOrderIndex(a.role))[0]?.role

    openOverlayModal({
      component: AssignmentModal,
      componentProps: {
        message: {
          rfcToBeId,
          role: role ?? pending[0]?.slug ?? latestOpenRole,
          assignments: currentAssignments(props.rfcToBe.assignmentSet)
        } satisfies AssignmentMessageProps,
        people: props.people,
        peopleWorkload: calculatePeopleWorkload(clusters, queueItems),
        clusters,
        onSuccess: props.onSuccess
      }
    }).catch((e) => {
      if (e === undefined) {
        // ignore... it's just signalling that the modal has closed
      } else {
        console.error(e)
      }
    })
  } catch (e) {
    console.error(e)
  } finally {
    isLoadingAssignmentModal.value = false
  }
}
</script>
