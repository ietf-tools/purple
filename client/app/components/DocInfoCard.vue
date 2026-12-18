<template>
  <BaseCard>
    <template #header>
      <CardHeader :title="`Document Info${props.isReadOnly ? ' (partly read only)' : ''}`" />
    </template>
    <div v-if="rfcToBe">
      <DescriptionList>
        <DescriptionListItem term="Disposition" :spacing="spacing">
          <DescriptionListDetails>
            <PatchRfcToBeField
              :is-read-only="true"
              :ui-mode="{
                type: 'select',
                options: dispositionOptions,
                initialValue: rfcToBe.disposition?.slug
              }"
              :draft-name="rfcToBe.name ?? ''"
              :on-success="props.refresh">
              <div class="flex items-center gap-2">
                <BaseBadge
                  :label="rfcToBe.disposition?.name ?? rfcToBe.disposition?.slug"
                  :color="dispositionColor(rfcToBe.disposition?.slug)"
                  :title="
                    rfcToBe.disposition?.slug === 'in_progress'
                      ? 'In the RPC queue, not yet published.'
                      : undefined
                  " />
                <span
                  v-if="rfcToBe.disposition?.slug === 'published' && rfcToBe.publishedAt"
                  class="text-sm text-gray-600">
                  {{ DateTime.fromJSDate(rfcToBe.publishedAt).toLocaleString(DateTime.DATE_FULL) }}
                </span>
              </div>
            </PatchRfcToBeField>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Work state" :spacing="spacing">
          <DescriptionListDetails>
            <div v-if="rfcToBe.disposition?.slug === 'in_progress'" class="flex items-center gap-2">
              <template v-if="rfcToBe.blockingReasons?.some((r) => r.resolved == null)">
                <BaseBadge
                  v-if="rfcToBe.rpcProcessing"
                  label="RPC Processing"
                  color="sky"
                  title="The RPC is working on input received during final review. This time counts as RPC work time." />
                <BaseBadge
                  :label="rfcToBe.rpcProcessing ? 'partly blocked' : 'blocked'"
                  color="red"
                  title="The RPC is waiting on outside input, such as authors, an action holder, or missing normative references." />
                <ul class="list-disc list-inside text-xs text-gray-500 leading-tight">
                  <li
                    v-for="br in rfcToBe.blockingReasons.filter((r) => r.resolved == null)"
                    :key="br.reason?.slug">
                    {{ formatBlockingReason(br) ?? '(no name)' }}
                  </li>
                </ul>
              </template>
              <BaseBadge
                v-else-if="rfcToBe.assignmentSet?.length"
                label="RPC working"
                color="sky"
                title="Someone at the RPC has an open assignment on this document." />
              <BaseBadge
                v-else
                label="Waiting for RPC"
                color="gray"
                title="Not blocked, but nobody at the RPC has an open assignment on this document." />
            </div>
            <span v-else class="text-sm text-gray-500">(none)</span>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Title" :spacing="spacing">
          <DescriptionListDetails>
            <PatchRfcToBeField
              fieldName="title"
              :is-read-only="props.isReadOnly"
              :ui-mode="{
                type: 'textbox',
                placeholder: 'title',
                rows: 5,
                initialValue: rfcToBe.title
              }"
              :draft-name="rfcToBe.name!"
              :on-success="props.refresh">
              {{ rfcToBe.title }}
            </PatchRfcToBeField>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Authors" :spacing="spacing">
          <DescriptionListDetails>
            <div class="w-full flex flex-row items-center h-full mx-0 text-sm font-medium">
              <div v-if="rfcToBe.authors.length === 0">None</div>
              <div v-else class="w-full">
                <div v-for="author of rfcToBe.authors" :key="author.id" class="py-1">
                  <a
                    :href="author.email ? datatrackerLinks.personByEmail(author.email) : undefined"
                    :class="ANCHOR_STYLE">
                    <span :class="ANCHOR_STYLE">{{ author.titlepageName }}</span>
                    <span :class="PERSON_ID_STYLE" v-if="author.email"
                      >{{ SPACE }}{{ ` (${author.email})` }}</span
                    >
                    <span v-if="author.isEditor">(editor)</span>
                  </a>
                  <div class="text-xs text-gray-500" v-if="author.affiliation">
                    {{ author.affiliation }}
                  </div>
                </div>
              </div>
              <div v-if="!props.isReadOnly">
                <Anchor
                  :href="draftAssignmentsHref(props.rfcToBe?.name, 'edit-authors')"
                  :class="[classForBtnType.outline, 'px-2 py-1']">
                  <Icon name="uil:pen" />
                </Anchor>
              </div>
            </div>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="RFC Number" :spacing="spacing">
          <DescriptionListDetails>
            <PatchRfcToBeField
              fieldName="rfcNumber"
              :is-read-only="props.isReadOnly"
              :ui-mode="{
                type: 'textbox',
                isNumber: true,
                rows: 1,
                placeholder: 'RFC #',
                initialValue: rfcToBe.rfcNumber?.toString()
              }"
              :draft-name="rfcToBe.name ?? ''"
              :on-success="props.refresh">
              <div class="font-mono">
                {{ rfcToBe.rfcNumber || '(none)' }}
              </div>
            </PatchRfcToBeField>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Group" :spacing="spacing">
          <DescriptionListDetails>
            <PatchRfcToBeField
              fieldName="group"
              :is-read-only="props.isReadOnly"
              :ui-mode="{
                type: 'textbox',
                rows: 1,
                placeholder: 'Group Acronym',
                initialValue: rfcToBe.group
              }"
              :draft-name="rfcToBe.name ?? ''"
              :on-success="props.refresh">
              <div class="font-mono">
                {{ rfcToBe.group || '(none)' }}
              </div>
            </PatchRfcToBeField>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Pages" :spacing="spacing">
          <DescriptionListDetails>
            <PatchRfcToBeField
              fieldName="pages"
              :is-read-only="false"
              :ui-mode="{
                type: 'textbox',
                placeholder: '# of pages',
                isNumber: true,
                rows: 1,
                initialValue: rfcToBe.pages?.toString()
              }"
              :draft-name="rfcToBe.name ?? ''"
              :on-success="props.refresh">
              {{ rfcToBe.pages?.toString() }}
            </PatchRfcToBeField>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="IESG Contact" :spacing="spacing">
          <DescriptionListDetails>
            <PersonSearchField
              :person="rfcToBe.iesgContact"
              :is-read-only="props.isReadOnly"
              :on-save="(id) => patchPerson('iesgContactId', id)" />
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Document Shepherd" :spacing="spacing">
          <DescriptionListDetails>
            <PersonSearchField
              :person="rfcToBe.shepherd"
              :is-read-only="props.isReadOnly"
              :on-save="(id) => patchPerson('shepherdId', id)" />
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Stream Manager" :spacing="spacing">
          <DescriptionListDetails>
            <PersonSearchField
              :person="rfcToBe.streamManager"
              :is-read-only="props.isReadOnly"
              :on-save="(id) => patchPerson('streamManagerId', id)" />
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Stream" :spacing="spacing">
          <DescriptionListDetails>
            <PatchRfcToBeField
              fieldName="streamSlug"
              :is-read-only="false"
              :ui-mode="{
                type: 'select',
                options: loadStreams,
                initialValue: rfcToBe.stream?.slug
              }"
              :draft-name="rfcToBe.name ?? ''"
              :on-success="props.refresh">
              <span class="flex-1">
                {{ rfcToBe.stream?.name ?? rfcToBe.stream?.slug }}
              </span>
            </PatchRfcToBeField>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Boilerplate" :spacing="spacing">
          <DescriptionListDetails>
            <PatchRfcToBeField
              fieldName="boilerplateSlug"
              :is-read-only="props.isReadOnly"
              :ui-mode="{
                type: 'select',
                options: loadBoilerplates,
                initialValue: rfcToBe.boilerplate?.slug
              }"
              :draft-name="rfcToBe.name ?? ''"
              :on-success="props.refresh">
              {{ rfcToBe.boilerplate?.name ?? rfcToBe.boilerplate?.slug }}
            </PatchRfcToBeField>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Submitted Format" :spacing="spacing">
          <DescriptionListDetails>
            <PatchRfcToBeField
              fieldName="submittedFormatSlug"
              :is-read-only="props.isReadOnly"
              :ui-mode="{
                type: 'select',
                options: loadFormats,
                initialValue: rfcToBe.submittedFormat?.slug
              }"
              :draft-name="rfcToBe.name ?? ''"
              :on-success="props.refresh">
              {{ rfcToBe.submittedFormat?.name ?? rfcToBe.submittedFormat?.slug }}
            </PatchRfcToBeField>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Subseries" :spacing="spacing">
          <DescriptionListDetails>
            <template v-if="rfcToBe.subseries && rfcToBe.subseries.length > 0">
              <div v-for="(sub, idx) in rfcToBe.subseries" :key="idx">
                <EditSubseries
                  :id="rfcToBe.id"
                  :initial-subseries="sub"
                  :on-success="() => props.refresh?.()">
                  {{ sub.displayName
                  }}<template v-if="idx < rfcToBe.subseries.length - 1">, </template>
                </EditSubseries>
              </div>
            </template>
            <template v-else>
              <EditSubseries
                :id="rfcToBe.id"
                :initial-subseries="null"
                :on-success="() => props.refresh?.()">
                (none)
              </EditSubseries>
            </template>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Status" :spacing="spacing">
          <DescriptionListDetails>
            <PatchRfcToBeField
              fieldName="stdLevelSlug"
              :is-read-only="false"
              :ui-mode="{
                type: 'select',
                options: loadStandardLevels,
                initialValue: rfcToBe.stdLevel?.slug
              }"
              :draft-name="rfcToBe.name ?? ''"
              :on-success="props.refresh">
              {{ rfcToBe.stdLevel?.name ?? rfcToBe.stdLevel?.slug }}
              <span
                v-if="
                  rfcToBe.publicationStdLevel &&
                  rfcToBe.publicationStdLevel.slug !== rfcToBe.stdLevel?.slug
                ">
                (published as
                {{ rfcToBe.publicationStdLevel.name ?? rfcToBe.publicationStdLevel.slug }})
              </span>
              <span
                v-if="
                  rfcToBe.draft?.intendedStdLevel &&
                  rfcToBe.draft?.intendedStdLevel.slug !== rfcToBe.stdLevel?.slug
                ">
                (draft intended as {{ rfcToBe.draft?.intendedStdLevel.name }})
              </span>
            </PatchRfcToBeField>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Consensus" :spacing="spacing">
          <DescriptionListDetails>
            <PatchRfcToBeField
              fieldName="consensus"
              :is-read-only="props.isReadOnly"
              :ui-mode="{
                type: 'checkbox',
                label: 'consensus?',
                initialValue: rfcToBe.consensus ?? false
              }"
              :draft-name="rfcToBe.name ?? ''"
              :on-success="props.refresh">
              <div class="w-full flex justify-between">
                <div>
                  <span v-if="rfcToBe.consensus === true" class="text-green-600"> Yes </span>
                  <span v-else-if="rfcToBe.consensus === false" class="text-red-600"> No </span>
                  <span v-else> Unknown </span>
                </div>
              </div>
            </PatchRfcToBeField>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Obsoletes" :spacing="spacing">
          <DescriptionListDetails>
            <div
              v-if="!isEditingObsoletes"
              class="w-full flex flex-row items-center h-full mx-0 text-sm font-medium">
              <div v-if="obsoletes && obsoletes.length > 0" class="flex-1">
                <span v-for="(doc, idx) in obsoletes" :key="doc.id">
                  <NuxtLink :to="relatedDocHref(doc)" class="text-blue-600 hover:underline">
                    RFC {{ doc.targetRfcNumber }} </NuxtLink
                  ><template v-if="idx < obsoletes.length - 1">, </template>
                </span>
              </div>
              <div v-else class="flex-1 text-gray-500">(none)</div>
              <div>
                <button
                  type="button"
                  @click="isEditingObsoletes = true"
                  :class="[classForBtnType.outline, 'px-2 py-1']">
                  <Icon name="uil:pen" />
                </button>
              </div>
            </div>
            <div v-else class="w-full flex flex-col gap-2">
              <div v-if="obsoletes && obsoletes.length > 0" class="space-y-1">
                <div
                  v-for="doc in obsoletes"
                  :key="doc.id"
                  class="flex items-center justify-between text-sm">
                  <NuxtLink :to="relatedDocHref(doc)" class="text-blue-600 hover:underline">
                    RFC {{ doc.targetRfcNumber }}
                  </NuxtLink>
                  <button
                    type="button"
                    v-if="doc.id"
                    @click="removeRelatedDocument(doc.id)"
                    class="text-red-600 hover:text-red-800 px-2 py-1">
                    <Icon name="uil:times" />
                  </button>
                </div>
              </div>
              <div v-else class="text-sm text-gray-500">(none)</div>
              <div class="flex gap-2">
                <input
                  v-model="newObsoletesRfc"
                  type="text"
                  placeholder="RFC number (e.g., 9999)"
                  class="flex-1 px-3 py-1 text-sm border rounded"
                  ref="newObsoletesInput"
                  @keyup.enter="addRelatedDocument(newObsoletesRfc, 'obs')" />
                <button
                  type="button"
                  @click="addRelatedDocument(newObsoletesRfc, 'obs')"
                  :disabled="!newObsoletesRfc"
                  class="px-3 py-1 text-sm bg-blue-600 text-white rounded disabled:bg-gray-300">
                  Add
                </button>
              </div>
              <div class="flex justify-end">
                <button
                  type="button"
                  @click="isEditingObsoletes = false"
                  class="text-xs text-gray-500 hover:text-gray-700 underline">
                  Done
                </button>
              </div>
            </div>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Updates" :spacing="spacing">
          <DescriptionListDetails>
            <div
              v-if="!isEditingUpdates"
              class="w-full flex flex-row items-center h-full mx-0 text-sm font-medium">
              <div v-if="updates && updates.length > 0" class="flex-1">
                <span v-for="(doc, idx) in updates" :key="doc.id">
                  <NuxtLink :to="relatedDocHref(doc)" class="text-blue-600 hover:underline">
                    RFC {{ doc.targetRfcNumber }} </NuxtLink
                  ><template v-if="idx < updates.length - 1">, </template>
                </span>
              </div>
              <div v-else class="flex-1 text-gray-500">(none)</div>
              <div>
                <button
                  type="button"
                  @click="isEditingUpdates = true"
                  :class="[classForBtnType.outline, 'px-2 py-1']">
                  <Icon name="uil:pen" />
                </button>
              </div>
            </div>
            <div v-else class="w-full flex flex-col gap-2">
              <div v-if="updates && updates.length > 0" class="space-y-1">
                <div
                  v-for="doc in updates"
                  :key="doc.id"
                  class="flex items-center justify-between text-sm">
                  <NuxtLink :to="relatedDocHref(doc)" class="text-blue-600 hover:underline">
                    RFC {{ doc.targetRfcNumber }}
                  </NuxtLink>
                  <button
                    type="button"
                    v-if="doc.id"
                    @click="removeRelatedDocument(doc.id)"
                    class="text-red-600 hover:text-red-800 px-2 py-1">
                    <Icon name="uil:times" />
                  </button>
                </div>
              </div>
              <div v-else class="text-sm text-gray-500">(none)</div>
              <div class="flex gap-2">
                <input
                  v-model="newUpdatesRfc"
                  type="text"
                  placeholder="RFC number (e.g., 9999)"
                  class="flex-1 px-3 py-1 text-sm border rounded"
                  ref="newUpdatesInput"
                  @keyup.enter="addRelatedDocument(newUpdatesRfc, 'updates')" />
                <button
                  type="button"
                  @click="addRelatedDocument(newUpdatesRfc, 'updates')"
                  :disabled="!newUpdatesRfc"
                  class="px-3 py-1 text-sm bg-blue-600 text-white rounded disabled:bg-gray-300">
                  Add
                </button>
              </div>
              <div class="flex justify-end">
                <button
                  type="button"
                  @click="isEditingUpdates = false"
                  class="text-xs text-gray-500 hover:text-gray-700 underline">
                  Done
                </button>
              </div>
            </div>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Obsoleted By" :spacing="spacing">
          <DescriptionListDetails>
            <div v-if="obsoletedBy && obsoletedBy.length > 0" class="text-sm font-medium">
              <span v-for="(doc, idx) in obsoletedBy" :key="doc.id">
                <NuxtLink :to="relatedDocHref(doc)" class="text-blue-600 hover:underline">
                  {{
                    doc.targetDisposition === 'published'
                      ? `RFC ${doc.targetRfcNumber}`
                      : doc.targetDraftName
                  }} </NuxtLink
                ><template v-if="idx < obsoletedBy.length - 1">, </template>
              </span>
            </div>
            <div v-else class="text-sm text-gray-500">(none)</div>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Updated By" :spacing="spacing">
          <DescriptionListDetails>
            <div v-if="updatedBy && updatedBy.length > 0" class="text-sm font-medium">
              <span v-for="(doc, idx) in updatedBy" :key="doc.id">
                <NuxtLink :to="relatedDocHref(doc)" class="text-blue-600 hover:underline">
                  {{
                    doc.targetDisposition === 'published'
                      ? `RFC ${doc.targetRfcNumber}`
                      : doc.targetDraftName
                  }} </NuxtLink
                ><template v-if="idx < updatedBy.length - 1">, </template>
              </span>
            </div>
            <div v-else class="text-sm text-gray-500">(none)</div>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Revision" :spacing="spacing">
          <DescriptionListDetails>
            <PatchRfcToBeField
              fieldName="rev"
              :is-read-only="props.isReadOnly"
              :ui-mode="{
                type: 'textbox',
                placeholder: 'e.g. 14',
                rows: 1,
                initialValue: rfcToBe.rev || undefined
              }"
              :draft-name="rfcToBe.name ?? ''"
              :on-success="props.refresh">
              <span class="font-mono">{{ rfcToBe.rev || '(none)' }}</span>
              <span
                v-if="rfcToBe.initialRev && rfcToBe.initialRev !== rfcToBe.rev"
                class="ml-1 font-mono text-gray-400 dark:text-neutral-500"
                title="Initial revision submitted"
                >({{ rfcToBe.initialRev }})</span
              >
            </PatchRfcToBeField>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Repository" :spacing="spacing">
          <DescriptionListDetails>
            <PatchRfcToBeField
              fieldName="repository"
              :is-read-only="props.isReadOnly"
              :ui-mode="{
                type: 'textbox',
                rows: 1,
                placeholder: 'e.g., rfc-editor-drafts/{draft_name}',
                initialValue: rfcToBe.repository
              }"
              :draft-name="rfcToBe.name ?? ''"
              :on-success="props.refresh">
              <div class="font-mono">
                <a
                  v-if="rfcToBe.repository"
                  :href="`https://www.github.com/${rfcToBe.repository}`"
                  target="_blank"
                  rel="noopener noreferrer"
                  class="text-blue-600 hover:underline">
                  {{ rfcToBe.repository }}
                </a>
                <span v-else>(none)</span>
                <BaseButton
                  v-if="!rfcToBe.repository && !props.isReadOnly"
                  class="ml-2"
                  size="xs"
                  btn-type="outline"
                  :disabled="isCreatingRepo"
                  @click="createRepo">
                  Create repo
                </BaseButton>
              </div>
              <p
                v-if="rfcToBe.repository"
                class="text-xs text-gray-400 dark:text-neutral-500 mt-0.5">
                click link to test
              </p>
            </PatchRfcToBeField>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Additional Emails" :spacing="spacing">
          <DescriptionListDetails>
            <div
              v-if="!isEditingAdditionalEmails"
              class="w-full flex flex-row items-center h-full mx-0 text-sm font-medium">
              <div v-if="additionalEmails && additionalEmails.length > 0" class="w-full">
                <div v-for="email in additionalEmails" :key="email.id">
                  {{ email.email }}
                </div>
              </div>
              <div v-else class="flex-1 text-gray-500">(none)</div>
              <div v-if="!props.isReadOnly">
                <button
                  type="button"
                  @click="isEditingAdditionalEmails = true"
                  :class="[classForBtnType.outline, 'px-2 py-1']">
                  <Icon name="uil:pen" />
                </button>
              </div>
            </div>
            <div v-else class="w-full flex flex-col gap-2">
              <div v-if="additionalEmails && additionalEmails.length > 0" class="space-y-1">
                <div
                  v-for="email in additionalEmails"
                  :key="email.id"
                  class="flex items-center justify-between text-sm">
                  <span>{{ email.email }}</span>
                  <button
                    type="button"
                    v-if="email.id"
                    @click="removeEmail(email.id)"
                    class="text-red-600 hover:text-red-800 px-2 py-1">
                    <Icon name="uil:trash" />
                  </button>
                </div>
              </div>
              <div v-else class="text-sm text-gray-500">(none)</div>
              <div class="flex gap-2">
                <input
                  v-model="newEmail"
                  type="email"
                  placeholder="email@example.com"
                  class="flex-1 px-3 py-1 text-sm border rounded"
                  ref="newEmailInput"
                  @keyup.enter="addEmail" />
                <button
                  type="button"
                  @click="addEmail"
                  :disabled="!newEmail"
                  class="px-3 py-1 text-sm bg-blue-600 text-white rounded disabled:bg-gray-300">
                  Add
                </button>
              </div>
              <div class="flex justify-end">
                <button
                  type="button"
                  @click="isEditingAdditionalEmails = false"
                  class="text-xs text-gray-500 hover:text-gray-700 underline">
                  Done
                </button>
              </div>
            </div>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Keywords" :spacing="spacing">
          <DescriptionListDetails>
            <PatchRfcToBeField
              fieldName="keywords"
              :is-read-only="false"
              :ui-mode="{
                type: 'textbox',
                rows: 1,
                placeholder: 'e.g., keyword1, keyword2',
                initialValue: rfcToBe.keywords
              }"
              :draft-name="rfcToBe.name ?? ''"
              :on-success="props.refresh">
              <div class="font-mono">
                <span v-if="rfcToBe.keywords">{{ rfcToBe.keywords }}</span>
                <span v-else>(none)</span>
              </div>
            </PatchRfcToBeField>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="External Deadline" :spacing="spacing">
          <DescriptionListDetails>
            <PatchRfcToBeField
              fieldName="externalDeadline"
              :is-read-only="props.isReadOnly"
              :ui-mode="{
                type: 'date',
                initialValue: rfcToBe.externalDeadline
                  ? jsDateToInputTypeDate(rfcToBe.externalDeadline)
                  : undefined
              }"
              :draft-name="rfcToBe.name ?? ''"
              :on-success="props.refresh">
              <span>{{
                rfcToBe.externalDeadline
                  ? DateTime.fromJSDate(rfcToBe.externalDeadline, { zone: 'utc' }).toLocaleString(
                      DateTime.DATE_FULL
                    )
                  : '(none)'
              }}</span>
            </PatchRfcToBeField>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Internal Goal" :spacing="spacing">
          <DescriptionListDetails>
            <PatchRfcToBeField
              fieldName="internalGoal"
              :is-read-only="props.isReadOnly"
              :ui-mode="{
                type: 'date',
                initialValue: rfcToBe.internalGoal
                  ? jsDateToInputTypeDate(rfcToBe.internalGoal)
                  : undefined
              }"
              :draft-name="rfcToBe.name ?? ''"
              :on-success="props.refresh">
              <span>{{
                rfcToBe.internalGoal
                  ? DateTime.fromJSDate(rfcToBe.internalGoal, { zone: 'utc' }).toLocaleString(
                      DateTime.DATE_FULL
                    )
                  : '(none)'
              }}</span>
            </PatchRfcToBeField>
          </DescriptionListDetails>
        </DescriptionListItem>
        <DescriptionListItem term="Abstract" :spacing="spacing" class="col-span-2">
          <DescriptionListDetails>
            <PatchRfcToBeField
              fieldName="_abstract"
              :is-read-only="props.isReadOnly"
              :ui-mode="{
                type: 'textbox',
                placeholder: 'Abstract',
                rows: 8,
                initialValue: rfcToBe._abstract ?? ''
              }"
              :draft-name="rfcToBe.name ?? ''"
              :on-success="props.refresh">
              <span class="whitespace-pre-wrap text-sm">{{ rfcToBe._abstract }}</span>
            </PatchRfcToBeField>
          </DescriptionListDetails>
        </DescriptionListItem>
      </DescriptionList>
      <div v-if="rfcToBe.disposition?.slug === 'in_progress'" class="flex justify-end mt-6">
        <button
          type="button"
          class="text-sm text-gray-500 underline hover:text-red-600 dark:text-neutral-400 dark:hover:text-red-400"
          @click="isWithdrawDialogShown = true">
          Withdraw document…
        </button>
      </div>
      <WithdrawDraftDialog
        v-model:is-shown="isWithdrawDialogShown"
        :draft-name="props.draftName"
        @success="emit('withdrawn')" />
    </div>
  </BaseCard>
</template>

<script setup lang="ts">
import { DateTime } from 'luxon'
import {
  type RfcToBe,
  type ColorEnum,
  type RpcRelatedDocument,
  ResponseError
} from '~/purple_client'
import { jsDateToInputTypeDate } from '~/utils/form'
import EditSubseries from './EditSubseries.vue'
import { useDatatrackerLinks } from '~/composables/useDatatrackerLinks'
import { documentPathBuilder, draftAssignmentsHref } from '~/utils/url'
import { classForBtnType } from '~/utils/button'
import type { SelectOption } from '~/utils/html'
import { dispositionValues } from '~/utils/document_relations-utils'
import { formatBlockingReason } from '~/utils/finalreviews'

const datatrackerLinks = useDatatrackerLinks()

const isCreatingRepo = ref(false)

// Retries repository creation after it failed on import. The work runs in the
// background: on success the repository field is filled, a failure is notified.
async function createRepo() {
  if (!props.rfcToBe?.name) return
  isCreatingRepo.value = true
  try {
    await api.documentsCreateRepo({ draftName: props.rfcToBe.name })
    snackbar.add({
      type: 'success',
      title: 'Creating repo',
      text: 'It will show here once created; you will get a notification if it fails.'
    })
  } catch (error) {
    snackbarForErrors({ snackbar, error, defaultTitle: 'Could not start creating the repo' })
  } finally {
    isCreatingRepo.value = false
  }
}

type PatchPersonField = 'streamManagerId' | 'shepherdId' | 'iesgContactId'

const patchPerson = async (field: PatchPersonField, personId: number | null) => {
  if (!props.rfcToBe?.name) return
  await api.documentsPartialUpdate({
    draftName: props.rfcToBe.name,
    patchedRfcToBeRequest: { [field]: personId }
  })
  await props.refresh?.()
}

type Props = {
  rfcToBe: RfcToBe | null | undefined
  draftName: string
  isReadOnly?: boolean
  refresh?: () => Promise<void>
}

const props = defineProps<Props>()
const emit = defineEmits<{
  update: [rfcToBe: RfcToBe]
  refresh: []
  withdrawn: []
}>()

const isWithdrawDialogShown = ref(false)

const api = useApi()
const snackbar = useSnackbar()

const { data: additionalEmails, refresh: refreshEmails } = await useAsyncData(
  () => `additional-emails-${props.draftName}`,
  () =>
    props.draftName
      ? api.documentsAdditionalEmailsList({ draftName: props.draftName })
      : Promise.resolve([]),
  { server: false, lazy: true, default: () => [] }
)

const isEditingAdditionalEmails = ref(false)
const newEmailInput = ref<HTMLInputElement | null>(null)

watch(isEditingAdditionalEmails, async (newValue) => {
  if (newValue) {
    await nextTick()
    newEmailInput.value?.focus()
  }
})

const newEmail = ref('')

const addEmail = async () => {
  if (!newEmail.value || !props.draftName) return
  try {
    await api.documentsAdditionalEmailsCreate({
      draftName: props.draftName,
      additionalEmailRequest: { email: newEmail.value }
    })
    newEmail.value = ''
    await refreshEmails()
    await props.refresh?.()
  } catch (error) {
    let msg = 'Failed to add email.'
    if (error instanceof ResponseError) {
      const data = await error.response.json()
      if (data?.email) {
        msg = data.email[0]
      }
    }
    snackbar.add({
      type: 'error',
      text: msg
    })
    console.error('Failed to add email:', error)
  }
}

const removeEmail = async (id: number) => {
  if (!props.draftName) return
  try {
    await api.documentsAdditionalEmailsDestroy({ draftName: props.draftName, id })
    await refreshEmails()
    await props.refresh?.()
  } catch (error) {
    console.error('Failed to remove email:', error)
  }
}

const { data: relatedDocs, refresh: refreshRelatedDocs } = await useAsyncData(
  () => `related-${props.draftName}`,
  () =>
    props.draftName
      ? api.documentsRelatedList({ draftName: props.draftName })
      : Promise.resolve([]),
  { server: false, lazy: true, default: () => [] }
)

const obsoletes = computed(() => relatedDocs.value?.filter((d) => d.relationship === 'obs') ?? [])
const updates = computed(() => relatedDocs.value?.filter((d) => d.relationship === 'updates') ?? [])
const obsoletedBy = computed(
  () => relatedDocs.value?.filter((d) => d.relationship === 'obsoleted_by') ?? []
)
const updatedBy = computed(
  () => relatedDocs.value?.filter((d) => d.relationship === 'updated_by') ?? []
)

const relatedDocHref = (doc: RpcRelatedDocument) =>
  documentPathBuilder({
    name: doc.targetDraftName,
    rfcNumber: doc.targetRfcNumber,
    disposition: doc.targetDisposition
  })

const isEditingObsoletes = ref(false)
const isEditingUpdates = ref(false)
const newObsoletesRfc = ref('')
const newUpdatesRfc = ref('')
const newObsoletesInput = ref<HTMLInputElement | null>(null)
const newUpdatesInput = ref<HTMLInputElement | null>(null)

watch(isEditingObsoletes, async (newValue) => {
  if (newValue) {
    await nextTick()
    newObsoletesInput.value?.focus()
  }
})

watch(isEditingUpdates, async (newValue) => {
  if (newValue) {
    await nextTick()
    newUpdatesInput.value?.focus()
  }
})

const addRelatedDocument = async (rfcNumber: string, relationshipType: 'obs' | 'updates') => {
  if (!rfcNumber || !props.draftName || !props.rfcToBe || !props.rfcToBe.id) return

  // Parse RFC number - handle "9999" or "rfc9999" formats
  const cleaned = rfcNumber.toLowerCase().replace(/^rfc/, '').trim()
  if (!/^\d+$/.test(cleaned)) {
    snackbar.add({
      type: 'error',
      text: `"${rfcNumber}" is not an RFC number.`
    })
    return
  }

  try {
    await api.documentsRelatedCreate({
      draftName: props.draftName,
      createRpcRelatedDocumentRequest: {
        source: props.rfcToBe.id,
        relationship: relationshipType,
        targetRfcNumber: Number(cleaned)
      }
    })

    if (relationshipType === 'obs') {
      newObsoletesRfc.value = ''
    } else {
      newUpdatesRfc.value = ''
    }

    await refreshRelatedDocs()
    await props.refresh?.()
  } catch (error) {
    let msg = `Failed to add ${relationshipType === 'obs' ? 'obsoletes' : 'updates'} relationship.`

    if (error instanceof ResponseError) {
      const data = await error.response.json()
      if (data?.target_rfc_number) {
        msg = data.target_rfc_number[0]
      } else if (data?.detail) {
        msg = data.detail
      }
    }

    snackbar.add({
      type: 'error',
      text: msg
    })
    console.error('Failed to add related document:', error)
  }
}

const removeRelatedDocument = async (id: number) => {
  if (!props.draftName) return
  try {
    await api.documentsRelatedDestroy({ draftName: props.draftName, id })
    await refreshRelatedDocs()
    await props.refresh?.()
  } catch (error) {
    snackbar.add({
      type: 'error',
      text: 'Failed to remove relationship.'
    })
    console.error('Failed to remove related document:', error)
  }
}

const loadStreams = async (): Promise<SelectOption[]> => {
  const streamNames = await api.streamNamesList()
  return streamNames
    .filter((streamName) => streamName.used)
    .map((streamName) => {
      return {
        value: streamName.slug,
        label: streamName.name
      }
    })
}

const loadFormats = async (): Promise<SelectOption[]> => {
  const formatNames = await api.sourceFormatNamesList()
  return formatNames
    .filter((formatName) => formatName.used)
    .map((formatName) => {
      return {
        value: formatName.slug,
        label: formatName.name
      }
    })
}

const loadBoilerplates = async (): Promise<SelectOption[]> => {
  const boilerplates = await api.tlpBoilerplateChoiceNamesList()
  return boilerplates
    .filter((boilerplate) => boilerplate.used)
    .map((boilerplate) => {
      return {
        value: boilerplate.slug,
        label: boilerplate.name
      }
    })
}

const loadStandardLevels = async (): Promise<SelectOption[]> => {
  const standardLevels = await api.stdLevelNamesList()
  return standardLevels
    .filter((standardLevel) => standardLevel.used)
    .map((standardLevel) => {
      return {
        value: standardLevel.slug,
        label: standardLevel.name
      }
    })
}

const dispositionColor = (disposition: string | undefined): ColorEnum => {
  switch (disposition) {
    case 'created':
      return 'blue'
    case 'in_progress':
      return 'amber'
    case 'published':
      return 'green'
    case 'withdrawn':
      return 'red'
    default:
      return 'gray'
  }
}

const dispositionOptions = computed((): SelectOption[] => {
  return dispositionValues
    .filter((dispositionValue) => typeof dispositionValue === 'string')
    .map((dispositionValue) => {
      return {
        value: dispositionValue,
        label: dispositionValue
      }
    })
})

const spacing = computed(() => (props.isReadOnly ? 'small' : 'large'))
</script>
