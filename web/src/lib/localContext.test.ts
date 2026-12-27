import { test } from 'node:test'
import assert from 'node:assert/strict'
import { localContextWindow } from './localContext.ts'

const MODELS = [
  { value: 'glimmer:30b', context_window: 262144 },
  { value: 'qwen:27b', context_window: 131072 },
  { value: 'mystery:4b' },
]

test('a local chat whose window nobody stated is unknown, not a guess', () => {
  assert.equal(localContextWindow(true, undefined, 'glimmer:30b'), null)   // registry not loaded yet
  assert.equal(localContextWindow(true, MODELS, 'mystery:4b'), null)
})

test('each local model carries its own window', () => {
  assert.equal(localContextWindow(true, MODELS, 'glimmer:30b'), 262144)
  assert.equal(localContextWindow(true, MODELS, 'qwen:27b'), 131072)
})

test('the window survives the box going away', () => {
  localContextWindow(true, MODELS, 'glimmer:30b')
  assert.equal(localContextWindow(true, [], 'glimmer:30b'), 262144)
})

test('a cloud chat has no local window, whatever its model is called', () => {
  assert.equal(localContextWindow(false, undefined, 'opus'), undefined)
  assert.equal(localContextWindow(false, MODELS, 'glimmer:30b'), undefined)
})
