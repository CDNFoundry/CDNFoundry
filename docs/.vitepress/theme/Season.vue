<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { banner, fall, restore, seasonOn, toggle } from '../../../core/resources/season/season.js'

// Shown only while a new year is celebrated, by the date of the reader. The drawing loads then, and never otherwise.
const props = defineProps<{ part: 'greeting' | 'scene' | 'toggle' }>()
const place = ref<HTMLElement>()
const drawings = import.meta.glob<string>('../../../core/resources/season/*.svg', { query: '?raw', import: 'default' })
let layer: HTMLElement | undefined

onMounted(async () => {
  const season = seasonOn()
  if (!season) return
  restore()
  if (props.part === 'toggle') {
    place.value?.append(toggle())
    return
  }
  const drawing = await drawings[`../../../core/resources/season/${season.name}.svg`]()
  if (!place.value) return
  place.value.append(banner(season, drawing, props.part === 'greeting'))
  if (props.part === 'greeting') {
    layer = fall(season)
    document.body.append(layer)
  }
})
onBeforeUnmount(() => layer?.remove())
</script>

<template><div ref="place" :class="`cdnf-season cdnf-season-${part}`"></div></template>
