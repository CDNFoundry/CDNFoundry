<template>
  <figure
    ref="figure"
    class="cdnf-diagram"
    :class="{
      'cdnf-diagram-failed': failure,
      'cdnf-diagram-expanded': expanded,
      'cdnf-diagram-live': liveFlow && onScreen,
      'cdnf-diagram-stepping': stepIndex >= 0
    }"
    :aria-busy="rendering ? 'true' : 'false'"
    @keydown.esc.prevent.stop="closeExpanded"
  >
    <div v-if="renderedSvg" class="cdnf-diagram-toolbar" role="toolbar" aria-label="Diagram controls">
      <div v-if="stepCount > 0" class="cdnf-diagram-group" role="group" aria-label="Step through the flow">
        <button
          v-if="!reducedMotion"
          type="button"
          class="cdnf-diagram-button"
          :aria-pressed="playing ? 'true' : 'false'"
          @click="togglePlay"
        >
          {{ playing ? 'Pause' : 'Play' }}
        </button>
        <button type="button" class="cdnf-diagram-button" :disabled="stepIndex <= 0" @click="stepBack">
          Back
        </button>
        <button type="button" class="cdnf-diagram-button" :disabled="stepIndex >= stepCount - 1" @click="stepForward">
          Step
        </button>
        <button type="button" class="cdnf-diagram-button" :disabled="stepIndex < 0" @click="resetSteps">
          Reset
        </button>
      </div>
      <div v-if="hasMainPath && !reducedMotion" class="cdnf-diagram-group" role="group" aria-label="Main path">
        <button
          type="button"
          class="cdnf-diagram-button"
          :aria-pressed="liveFlow ? 'true' : 'false'"
          @click="liveFlow = !liveFlow"
        >
          {{ liveFlow ? 'Stop main path' : 'Animate main path' }}
        </button>
      </div>
      <div class="cdnf-diagram-group" role="group" aria-label="Zoom">
        <button type="button" class="cdnf-diagram-button" aria-label="Zoom out" :disabled="zoomPercent <= 25" @click="zoomBy(1 / 1.25)">
          &minus;
        </button>
        <button type="button" class="cdnf-diagram-button cdnf-diagram-fit" :aria-label="zoom === null ? 'Fit to width (current)' : 'Fit to width'" @click="fit">
          {{ zoom === null ? 'Fit' : zoomPercent + '%' }}
        </button>
        <button type="button" class="cdnf-diagram-button" aria-label="Zoom in" :disabled="zoomPercent >= 400" @click="zoomBy(1.25)">
          +
        </button>
      </div>
      <button
        type="button"
        class="cdnf-diagram-button cdnf-diagram-toggle"
        :aria-expanded="expanded ? 'true' : 'false'"
        @click="toggleExpanded"
      >
        {{ expanded ? 'Close large view' : 'View larger' }}
      </button>
    </div>
    <p v-if="stepCount > 0 && renderedSvg" class="cdnf-diagram-status" role="status" aria-live="polite">
      <template v-if="stepIndex < 0">Step mode: press Step to follow the flow one hop at a time.</template>
      <template v-else>Step {{ stepIndex + 1 }} of {{ stepCount }}<template v-if="stepLabel">: {{ stepLabel }}</template></template>
    </p>
    <div
      v-if="renderedSvg"
      ref="viewport"
      class="cdnf-diagram-svg"
      tabindex="0"
      role="group"
      aria-label="Diagram. Use the arrow keys to scroll, plus and minus to zoom, and zero to fit."
      @keydown="onViewportKey"
      v-html="renderedSvg"
    />
    <div v-else class="cdnf-diagram-fallback">
      <strong>{{ rendering ? 'Rendering diagram…' : 'Diagram source' }}</strong>
      <p v-if="failure">
        The interactive diagram could not render. The complete source remains
        visible below and the surrounding page describes the same flow.
      </p>
      <pre><code>{{ source }}</code></pre>
    </div>
  </figure>
</template>

<script lang="ts">
let chartSequence = 0
let renderQueue: Promise<void> = Promise.resolve()

function serialize(render: () => Promise<void>): Promise<void> {
  const result = renderQueue.then(render, render)
  renderQueue = result.catch(() => undefined)
  return result
}

const stepIntervalMilliseconds = 1600
const minimumZoom = 0.25
const maximumZoom = 4

// A flowchart edge id looks like L_From_To_0. Names may contain underscores, so try every split.
function nodesOfEdge(svg: Element, edgeId: string): Element[] {
  const match = /^L_(.+)_\d+$/.exec(edgeId)
  if (!match) {
    return []
  }
  const parts = match[1].split('_')
  for (let cut = 1; cut < parts.length; cut++) {
    const from = svg.querySelector(`[id^="flowchart-${parts.slice(0, cut).join('_')}-"]`)
    const to = svg.querySelector(`[id^="flowchart-${parts.slice(cut).join('_')}-"]`)
    if (from && to) {
      return [from, to]
    }
  }
  return []
}

interface Step {
  elements: Element[]
  label: string
}

function collectSteps(svg: SVGElement): Step[] {
  const flowEdges = Array.from(svg.querySelectorAll('path.flowchart-link'))
  if (flowEdges.length > 0) {
    const labels = Array.from(svg.querySelectorAll('.edgeLabels .edgeLabel'))
    const marked = flowEdges.filter((edge) => edge.classList.contains('edge-animation-slow') || edge.classList.contains('edge-animation-fast'))
    const chosen = marked.length > 0 ? marked : flowEdges
    return chosen.map((edge) => {
      const index = flowEdges.indexOf(edge)
      const label = labels[index]
      return {
        elements: [edge, ...(label ? [label] : []), ...nodesOfEdge(svg, edge.id)],
        label: (label?.textContent ?? '').trim()
      }
    })
  }

  // A wrapped message label is drawn as one text element per line. Group the lines by the arrow below them.
  const texts = Array.from(svg.querySelectorAll('.messageText'))
  const lines = Array.from(svg.querySelectorAll('.messageLine0, .messageLine1'))
  const middle = (element: Element): number => {
    const box = element.getBoundingClientRect()
    return box.top + box.height / 2
  }
  const lineMiddles = lines.map(middle)
  const grouped: Element[][] = lines.map(() => [])
  texts.forEach((text) => {
    const at = middle(text)
    let target = lineMiddles.findIndex((line) => line >= at - 1)
    if (target < 0) {
      target = lines.length - 1
    }
    if (target >= 0) {
      grouped[target].push(text)
    }
  })
  return lines.map((line, index) => ({
    elements: [...grouped[index], line],
    label: grouped[index].map((text) => (text.textContent ?? '').trim()).join(' ')
  }))
}
</script>

<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'

const props = defineProps<{
  graph: string
  steps?: boolean
}>()

const source = computed(() => decodeURIComponent(props.graph))
const renderedSvg = ref('')
const failure = ref('')
const rendering = ref(false)
const expanded = ref(false)
const figure = ref<HTMLElement | null>(null)
const viewport = ref<HTMLElement | null>(null)

const zoom = ref<number | null>(null)
const naturalWidth = ref(0)
const fitWidth = ref(0)
const zoomPercent = computed(() => {
  if (zoom.value !== null) {
    return Math.round(zoom.value * 100)
  }
  return naturalWidth.value > 0 && fitWidth.value > 0 ? Math.round((fitWidth.value / naturalWidth.value) * 100) : 100
})

const stepList = ref<Step[]>([])
const stepCount = computed(() => (props.steps ? stepList.value.length : 0))
const stepIndex = ref(-1)
const stepLabel = computed(() => (stepIndex.value >= 0 ? stepList.value[stepIndex.value]?.label ?? '' : ''))
const playing = ref(false)
const hasMainPath = ref(false)
const liveFlow = ref(false)
const onScreen = ref(true)
const reducedMotion = ref(false)

let observer: MutationObserver | undefined
let visibility: IntersectionObserver | undefined
let motionQuery: MediaQueryList | undefined
let timer: number | undefined
let active = true
let dark = false
let opener: Element | null = null

function closeExpanded(): void {
  const wasExpanded = expanded.value
  expanded.value = false
  document.documentElement.classList.remove('cdnf-diagram-open')
  document.removeEventListener('keydown', onDocumentKey)
  if (wasExpanded && opener instanceof HTMLElement) {
    opener.focus()
  }
  void nextTick(applyZoom)
}

function toggleExpanded(): void {
  if (expanded.value) {
    closeExpanded()
    return
  }
  opener = document.activeElement
  expanded.value = true
  document.documentElement.classList.add('cdnf-diagram-open')
  document.addEventListener('keydown', onDocumentKey)
  void nextTick(() => {
    applyZoom()
    viewport.value?.focus()
  })
}

function onDocumentKey(event: KeyboardEvent): void {
  if (event.key === 'Escape') {
    closeExpanded()
  }
}

function svgElement(): SVGElement | null {
  return viewport.value?.querySelector('svg') ?? null
}

function measure(): void {
  const svg = svgElement()
  if (!svg) {
    return
  }
  const box = svg.viewBox.baseVal
  naturalWidth.value = box && box.width > 0 ? box.width : svg.getBoundingClientRect().width
  svg.style.removeProperty('width')
  svg.style.removeProperty('max-width')
  svg.style.removeProperty('max-height')
  fitWidth.value = svg.getBoundingClientRect().width
  svg.style.setProperty('--cdnf-natural', `${Math.round(naturalWidth.value)}px`)
}

function applyZoom(): void {
  const svg = svgElement()
  if (!svg) {
    return
  }
  svg.style.removeProperty('width')
  svg.style.removeProperty('max-width')
  svg.style.removeProperty('max-height')
  svg.style.removeProperty('min-width')
  if (zoom.value === null) {
    fitWidth.value = svg.getBoundingClientRect().width
    return
  }
  const width = `${Math.round(naturalWidth.value * zoom.value)}px`
  svg.style.width = width
  svg.style.minWidth = width
  svg.style.maxWidth = 'none'
  svg.style.maxHeight = 'none'
}

function zoomBy(factor: number): void {
  const current = zoom.value ?? (naturalWidth.value > 0 ? fitWidth.value / naturalWidth.value : 1)
  zoom.value = Math.min(maximumZoom, Math.max(minimumZoom, current * factor))
  applyZoom()
}

function fit(): void {
  zoom.value = null
  applyZoom()
  if (viewport.value) {
    viewport.value.scrollTo({ left: 0, top: 0 })
  }
}

function onViewportKey(event: KeyboardEvent): void {
  if (event.ctrlKey || event.metaKey || event.altKey) {
    return
  }
  if (event.key === '+' || event.key === '=') {
    event.preventDefault()
    zoomBy(1.25)
  } else if (event.key === '-' || event.key === '_') {
    event.preventDefault()
    zoomBy(1 / 1.25)
  } else if (event.key === '0') {
    event.preventDefault()
    fit()
  }
}

function showStep(index: number): void {
  const svg = svgElement()
  if (!svg) {
    return
  }
  svg.querySelectorAll('.cdnf-step-active, .cdnf-step-done').forEach((element) => {
    element.classList.remove('cdnf-step-active', 'cdnf-step-done')
  })
  stepIndex.value = index
  stepList.value.forEach((step, position) => {
    if (position < index) {
      step.elements.forEach((element) => element.classList.add('cdnf-step-done'))
    }
  })
  const current = stepList.value[index]
  if (current) {
    current.elements.forEach((element) => {
      element.classList.remove('cdnf-step-done')
      element.classList.add('cdnf-step-active')
    })
  }
}

function stopPlaying(): void {
  playing.value = false
  if (timer !== undefined) {
    window.clearInterval(timer)
    timer = undefined
  }
}

function stepForward(): void {
  stopPlaying()
  showStep(Math.min(stepIndex.value + 1, stepCount.value - 1))
}

function stepBack(): void {
  stopPlaying()
  showStep(Math.max(stepIndex.value - 1, 0))
}

function resetSteps(): void {
  stopPlaying()
  showStep(-1)
}

function togglePlay(): void {
  if (playing.value) {
    stopPlaying()
    return
  }
  if (stepIndex.value >= stepCount.value - 1) {
    showStep(-1)
  }
  playing.value = true
  showStep(stepIndex.value + 1)
  timer = window.setInterval(() => {
    if (stepIndex.value >= stepCount.value - 1) {
      stopPlaying()
      return
    }
    showStep(stepIndex.value + 1)
  }, stepIntervalMilliseconds)
}

function prepareInteractions(): void {
  const svg = svgElement()
  stopPlaying()
  stepIndex.value = -1
  stepList.value = svg && props.steps ? collectSteps(svg) : []
  hasMainPath.value = !!svg?.querySelector('.edge-animation-slow, .edge-animation-fast')
  measure()
  applyZoom()
}

async function renderDiagram(): Promise<void> {
  rendering.value = true
  await serialize(async () => {
    if (!active) {
      return
    }

    try {
      const { default: mermaid } = await import('mermaid')
      // Mermaid measures each label once. Measure with the font the page really uses, not a fallback.
      await document.fonts.load('15px "Inter Variable"').catch(() => undefined)
      await document.fonts.ready
      mermaid.initialize({
        securityLevel: 'strict',
        startOnLoad: false,
        theme: dark ? 'dark' : 'neutral',
        themeVariables: {
          fontFamily: '"Inter Variable", ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif',
          fontSize: '15px'
        },
        flowchart: { useMaxWidth: true, htmlLabels: true, curve: 'basis' },
        sequence: { useMaxWidth: true, wrap: true, width: 170, messageMargin: 40 }
      })
      const id = `cdnf-mermaid-${++chartSequence}`
      const { svg } = await mermaid.render(id, source.value)
      if (active) {
        renderedSvg.value = svg
        failure.value = ''
        rendering.value = false
        await nextTick()
        prepareInteractions()
      }
    } catch (error) {
      if (active) {
        failure.value = error instanceof Error ? error.message : String(error)
        rendering.value = false
        console.error('CDNFoundry documentation diagram render failed', error)
      }
    }
  })
}

watch(liveFlow, () => {
  if (liveFlow.value) {
    stopPlaying()
  }
})

onMounted(async () => {
  dark = document.documentElement.classList.contains('dark')
  motionQuery = window.matchMedia('(prefers-reduced-motion: reduce)')
  reducedMotion.value = motionQuery.matches
  motionQuery.addEventListener('change', onMotionChange)
  observer = new MutationObserver(() => {
    const nextDark = document.documentElement.classList.contains('dark')
    if (nextDark !== dark) {
      dark = nextDark
      void renderDiagram()
    }
  })
  observer.observe(document.documentElement, {
    attributes: true,
    attributeFilter: ['class']
  })
  if (figure.value && 'IntersectionObserver' in window) {
    visibility = new IntersectionObserver((entries) => {
      onScreen.value = entries.some((entry) => entry.isIntersecting)
      if (!onScreen.value) {
        stopPlaying()
      }
    })
    visibility.observe(figure.value)
  }
  document.addEventListener('visibilitychange', onVisibilityChange)
  await renderDiagram()
})

function onMotionChange(event: MediaQueryListEvent): void {
  reducedMotion.value = event.matches
  if (event.matches) {
    stopPlaying()
    liveFlow.value = false
  }
}

function onVisibilityChange(): void {
  if (document.hidden) {
    stopPlaying()
  }
}

onUnmounted(() => {
  active = false
  stopPlaying()
  observer?.disconnect()
  visibility?.disconnect()
  motionQuery?.removeEventListener('change', onMotionChange)
  document.removeEventListener('visibilitychange', onVisibilityChange)
  closeExpanded()
})
</script>
