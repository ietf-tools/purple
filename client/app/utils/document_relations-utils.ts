import { startCase } from 'es-toolkit/string'
import { uniqBy } from 'es-toolkit/array'
import type { Cluster, RfcToBe } from '~/purple_client'

/**
 * These constants were calculated from DOM Bootstrap CSS variables
 * so they've been hardcoded to ensure same rendering
 * If you change them please test a lot.
 */
export const font_size = 14
export const line_height = font_size + 2
export const font_family = 'Arial,sans-serif'
export const font = `${font_size}px ${font_family}`
// Widen measured text so labels keep a margin inside the node circle
const LINE_WIDTH_BUFFER = 1.2
// Widen the target line so draft names wrap at fewer hyphens
const LINE_TARGET_WIDTH_FACTOR = 1.5
const RFC_LABEL_FONT_STYLE = 'italic'

export const green = '#198754'
export const blue = '#4d9efd'
export const purple = '#bb44bb'
export const orange = '#fd7e14'
export const cyan = '#0dcaf0'
export const yellow = '#ffc107'
export const red = '#ee828d'
export const pink = '#bb44bb'
export const teal = '#20c997'
export const white = '#fff'
export const black = '#212529'
export const gray200 = '#E5E7EB'
export const gray400 = '#ced4da'
export const gray800 = '#4e444a'

export type Relationship =
  | 'refqueue'
  | 'not-received' // implicit 1g
  | 'not-received-2g'
  | 'not-received-3g'

export const ref_type: Record<Relationship, string> = {
  refqueue: 'ref queue',
  'not-received': 'not received',
  'not-received-2g': 'not received 2g',
  'not-received-3g': 'not received 3g'
} as const

export const getHumanReadableRelationshipName = (relationship: string) => {
  return relationship in ref_type ? ref_type[relationship as keyof typeof ref_type] : relationship
}

export type Group = '' | 'none' | 'this group' | 'other group'
export type Level =
  | ''
  | 'Informational'
  | 'Experimental'
  | 'Proposed Standard'
  | 'Best Current Practice'
  | 'Draft Standard'

export const parseLevel = (maybeLevel: string): Level => {
  switch (maybeLevel) {
    case '':
      return ''
    case 'inf':
    case 'Informational':
      return 'Informational'
    case 'bcp':
    case 'Best Current Practice':
      return 'Best Current Practice'
    case 'draft':
    case 'Draft Standard':
      return 'Draft Standard'
    case 'exp':
    case 'Experimental':
      return 'Experimental'
    case 'ps':
    case 'Proposed Standard':
      return 'Proposed Standard'
  }
  console.warn('Unable to parse level: ', maybeLevel)
  return ''
}

export const dispositionValues = [
  undefined,
  'created',
  'in_progress',
  'published',
  'withdrawn'
] as const

type Disposition = (typeof dispositionValues)[number]

export const parseDisposition = (maybeDisposition: string | undefined | null): Disposition => {
  if (!maybeDisposition) return undefined

  switch (maybeDisposition) {
    case 'created':
    case 'in_progress':
    case 'published':
    case 'withdrawn':
      return maybeDisposition
  }
  console.warn('Unable to parse disposition: ', maybeDisposition)
  return undefined
}

export const parseRelationship = (maybeRelationship: string): Relationship => {
  switch (maybeRelationship) {
    case 'refqueue' satisfies Relationship:
    case 'not-received' satisfies Relationship:
    case 'not-received-2g' satisfies Relationship:
    case 'not-received-3g' satisfies Relationship:
      return maybeRelationship
  }
  console.warn('Unable to parse relationship: ', maybeRelationship)
  return 'not-received'
}

type CircleTheme = {
  fill: string
  textColor: string
  strokeWidth: number
  strokeStyle: 'solid' | 'dotted'
  text: Line[]
  tooltip?: string[]
}

// code partially adapted from
// https://observablehq.com/@mbostock/fit-text-to-circle
const wordsToLines = (words: string[]): Line[] => {
  const lines: Line[] = []

  let line_width_0 = Infinity

  const firstWord = words[0]

  if (!firstWord) {
    return []
  }

  let line: Line = {
    text: firstWord,
    width: line_width_0
  }

  const target_width =
    LINE_TARGET_WIDTH_FACTOR * Math.sqrt(measureWidth(words.join('').trim()) * line_height)
  for (let i = 0, n = words.length; i < n; ++i) {
    let line_text = `${line.text ? `${line.text}` : ''}${words[i]}`
    let line_width = measureWidth(line_text) * LINE_WIDTH_BUFFER
    if ((line_width_0 + line_width) / 2 < target_width) {
      line.width = line_width_0 = line_width
      line.text = line_text
    } else {
      line_width_0 = measureWidth(words[i] ?? '') * LINE_WIDTH_BUFFER
      line = { width: line_width_0, text: words[i] ?? '' }
      lines.push(line)
    }
  }
  return lines
}

function measureWidth(text: string, textFont: string = font): number {
  const context = document.createElement('canvas').getContext('2d')

  if (!context) {
    console.error({ context })
    throw Error('Unable to get canvas context. See console for more')
  }
  context.font = textFont
  return context.measureText(text).width
}

/**
 * If the API says nodes are !isReceived then reset the isBlocked flag
 */
export const normalizeData = (data: DataParam) => {
  return {
    nodes: data.nodes.map((node) => {
      return {
        ...node,
        isBlocked: !node.isReceived ? undefined : node.isBlocked
      }
    }),
    links: data.links
  }
}

const splitDraftNameIntoWords = (id: string): string[] => {
  return id.split(/-/g).map((part, index) => `${index > 0 ? '-' : ''}${part}`)
}

/** Label lines for a node: its draft name, then its RFC number in brackets if it has one. */
const nodeText = (node: NodeParam): Line[] => {
  const nameLines = wordsToLines([...splitDraftNameIntoWords(node.id)])
  if (node.rfcNumber === undefined) {
    return nameLines
  }
  const rfcLabel = `(RFC ${node.rfcNumber})`
  return [
    ...nameLines,
    {
      text: rfcLabel,
      width: measureWidth(rfcLabel, `${RFC_LABEL_FONT_STYLE} ${font}`) * LINE_WIDTH_BUFFER,
      style: `font-style: ${RFC_LABEL_FONT_STYLE}`
    }
  ]
}

const makeTooltip = (node: NodeParam): string[] | undefined => {
  const tooltip: string[] = []
  if (node.isReceived) {
    tooltip.push('Received.')
  } else if (node.isReceived === false) {
    tooltip.push('Not received.')
  }
  if (node.isBlocked) {
    tooltip.push('Blocked.')
  } else if (node.disposition) {
    if (node.disposition === 'published') {
      tooltip.push('Published.')
    } else {
      tooltip.push(`Disposition: ${startCase(node.disposition)}.`)
    }
  }
  return tooltip.length > 0 ? tooltip : undefined
}

/**
 * based on https://docs.google.com/spreadsheets/d/1WoPNZiFf9Hx4Qc6N5UE1-RKhYYNybBeCYZM72wL5TSM/edit?gid=0#gid=0
 */
export const getCircleTheme = (node: NodeParam): CircleTheme => {
  if (
    Boolean(node.isReceived) &&
    !node.hasNormRef &&
    !node.isBlocked &&
    node.disposition === 'in_progress'
  ) {
    return {
      fill: blue,
      textColor: black,
      strokeWidth: 2,
      strokeStyle: 'solid',
      text: nodeText(node),
      tooltip: makeTooltip(node)
    }
  }
  if (
    Boolean(node.isReceived) &&
    Boolean(node.hasNormRef) &&
    Boolean(node.hasNormRefInQueue) &&
    !node.isBlocked &&
    node.disposition === 'in_progress'
  ) {
    return {
      fill: green,
      textColor: black,
      strokeWidth: 2,
      strokeStyle: 'solid',
      text: nodeText(node),
      tooltip: makeTooltip(node)
    }
  }
  if (Boolean(node.isReceived) && Boolean(node.isBlocked)) {
    return {
      fill: pink,
      textColor: black,
      strokeWidth: 2,
      strokeStyle: 'solid',
      text: nodeText(node),
      tooltip: makeTooltip(node)
    }
  }
  if (!node.isReceived && Boolean(node.isNormRef)) {
    return {
      fill: orange,
      textColor: black,
      strokeWidth: 1,
      strokeStyle: 'dotted',
      text: nodeText(node),
      tooltip: makeTooltip(node)
    }
  }

  if (
    Boolean(node.isReceived) &&
    !node.hasNormRefInQueue &&
    (!node.hasNormRefBlocked || !node.isBlocked) &&
    node.disposition === 'published'
  ) {
    return {
      fill: gray200,
      textColor: black,
      strokeWidth: 0,
      strokeStyle: 'solid',
      text: nodeText(node),
      tooltip: makeTooltip(node)
    }
  }

  return {
    fill: black,
    textColor: white,
    strokeWidth: 0,
    strokeStyle: 'solid',
    text: nodeText(node),
    tooltip: makeTooltip(node)
  }
}

export type Line = {
  text: string
  width: number
  style?: string
}

export type Node = NodeParam & {
  x: number
  y: number
  r: number
  lines?: Line[]
  stroke?: number
}

export type Link = Omit<LinkParam, 'source' | 'target'> & {
  source: Node
  target: Node
  rel: Relationship
}

export type Data = {
  links: Link[]
  nodes: Node[]
}

export type NodeParam = {
  id: string
  url?: string
  isReceived?: boolean
  isBlocked?: boolean
  isNormRef?: boolean
  hasNormRef?: boolean
  hasNormRefBlocked?: boolean
  hasNormRefInQueue?: boolean
  disposition?: Disposition
  rfcNumber?: number | undefined
  rfcToBe?: RfcToBe
}

export type LinkParam = {
  source: string
  target: string
  rel: Relationship
}

export type DataParam = {
  links: LinkParam[]
  nodes: NodeParam[]
}

export const legendData: DataParam = {
  links: [
    { source: 'draft-has-normrefs-inqueue', target: 'draft-no-normref', rel: 'refqueue' },
    {
      source: 'draft-has-normrefs-inqueue',
      target: 'draft-has-unreceived-normrefs-blocked',
      rel: 'refqueue'
    },
    {
      source: 'draft-has-unreceived-normrefs-blocked',
      target: 'draft-not-received-2g',
      rel: 'not-received-2g'
    },
    {
      source: 'draft-has-unreceived-normrefs-blocked',
      target: 'draft-not-received-3g',
      rel: 'not-received-3g'
    },
    {
      source: 'draft-has-normrefs-inqueue',
      target: 'draft-not-received-normref',
      rel: 'not-received'
    }
  ],
  nodes: [
    {
      id: 'draft-no-normref',
      isReceived: true,
      isNormRef: true,
      hasNormRef: false,
      isBlocked: false,
      disposition: 'in_progress'
    }, // Normative reference, in progress
    {
      id: 'draft-has-normrefs-inqueue',
      isReceived: true,
      hasNormRef: true,
      hasNormRefInQueue: true,
      hasNormRefBlocked: false,
      isBlocked: false,
      disposition: 'in_progress'
    }, // Has normative ref in queue
    {
      id: 'draft-has-unreceived-normrefs-blocked',
      isReceived: true,
      isBlocked: true,
      isNormRef: true,
      hasNormRef: false
    }, // Blocked normative reference
    { id: 'draft-not-received-normref', isReceived: false, isNormRef: true }, // Not received, normative reference
    { id: 'draft-not-received-2g', isReceived: false, isNormRef: true }, // Not received, 2g
    { id: 'draft-not-received-3g', isReceived: false, isNormRef: true } // Not received, 3g
  ]
}

export const getClusterGraphData = (cluster: Cluster) => {
  const newClusterGraphData: DataParam = {
    links: [],
    nodes: []
  }

  const isNodeParam = (data: unknown): data is NodeParam => {
    const isANode = Boolean(data && typeof data === 'object' && 'id' in data)
    if (!isANode) {
      console.log('!IS A NODE', isANode, data)
    }
    return isANode
  }

  const isLinkParam = (data: unknown): data is LinkParam => {
    return Boolean(
      data && typeof data === 'object' && 'source' in data && 'target' in data && 'rel' in data
    )
  }

  let referenceNodes: NodeParam[] = []

  newClusterGraphData.nodes.push(
    ...(cluster.documents ?? [])
      .flatMap((clusterMember): NodeParam[] | null => {
        const { name, rfcNumber, disposition, references, isReceived, isBlocked, isNormref } =
          clusterMember

        const hasNormRef = references ? references.length > 0 : undefined
        const hasNormRefInQueue = references
          ? references.every((reference) => reference.relationship === 'refqueue')
          : undefined
        const hasNormRefBlocked = references
          ? references.some((reference) => reference.targetIsBlocked || !reference.targetIsReceived)
          : undefined

        referenceNodes.push(
          ...(references ?? []).flatMap((reference): NodeParam[] => {
            const { targetDraftName, targetIsReceived, targetRfcNumber, targetDisposition } =
              reference
            // source node is always a cluster member already in the graph; only create target nodes
            if (!targetDraftName) return []
            return [
              {
                id: targetDraftName,
                url: `/docs/${targetDraftName}`,
                isNormRef: true,
                isReceived: targetIsReceived ?? false,
                rfcNumber: targetRfcNumber ?? undefined,
                disposition: parseDisposition(targetDisposition)
              }
            ]
          })
        )

        return [
          {
            id: name,
            url: `/docs/${name}`,
            rfcNumber: rfcNumber ?? undefined,
            isReceived: isReceived ?? undefined,
            disposition: parseDisposition(disposition),
            isBlocked,
            isNormRef: isNormref ?? false,
            hasNormRef,
            hasNormRefInQueue,
            hasNormRefBlocked
          }
        ]
      })
      .filter(isNodeParam)
  )

  referenceNodes = referenceNodes.filter(
    // only include reference nodes if they weren't already mentioned
    (referenceNode) =>
      !newClusterGraphData.nodes.some((graphDataNode) => graphDataNode.id === referenceNode.id)
  )
  newClusterGraphData.nodes.push(...referenceNodes)

  newClusterGraphData.links.push(
    ...(cluster.documents ?? [])
      .flatMap((clusterMember): LinkParam[] | null => {
        const { references } = clusterMember

        return references
          ? references
              .map((reference): LinkParam | null => {
                const { draftName, targetDraftName, relationship } = reference

                if (draftName === undefined || targetDraftName === undefined) {
                  console.warn('Graph: cluster reference', reference, ' has undefined name(s)')
                  return null
                }

                return {
                  source: draftName,
                  target: targetDraftName,
                  rel: parseRelationship(relationship)
                }
              })
              .filter(isLinkParam)
          : null
      })
      .filter(isLinkParam)
  )

  newClusterGraphData.nodes = uniqBy(newClusterGraphData.nodes, (node) => node.id)
  newClusterGraphData.links = uniqBy(newClusterGraphData.links, (link) =>
    JSON.stringify([link.source, link.target, link.rel])
  )

  return newClusterGraphData
}
