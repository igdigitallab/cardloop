// Small rules of the chat's event handling (spec-102 review).
//
//   cd web && npm test
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { SSE_CATCH_UP_RUN_ID, addQueueItem, isDroppedCatchUp } from './chatEvents'
import { api } from '../api'

test('the catch-up nudge is ignored while this tab streams its own turn', () => {
  const nudge = { kind: 'run_end', outcome: 'ok', run_id: SSE_CATCH_UP_RUN_ID }
  assert.equal(isDroppedCatchUp(nudge, true), true)
  assert.equal(isDroppedCatchUp(nudge, false), false)
  assert.equal(isDroppedCatchUp({ kind: 'run_end', run_id: 'abc' }, true), false)
})

test('a queued item the strip already fetched is not listed twice', () => {
  const items = [{ id: '1', text: '/compact' }]
  assert.equal(addQueueItem(items, { id: '1', text: '/compact' }), items)
  assert.deepEqual(addQueueItem(items, { id: '2', text: 'x' }).map(i => i.id), ['1', '2'])
})

test('a reset names the chat the operator looks at', async () => {
  const sent: unknown[] = []
  const real = globalThis.fetch
  globalThis.fetch = (async (_url: unknown, init?: { body?: string }) => {
    sent.push(JSON.parse(init?.body ?? 'null'))
    return new Response(JSON.stringify({ ok: true, reset: true, handoff: false }))
  }) as typeof fetch
  try {
    await api.rotate('p', false, 'abcdef')
    await api.rotate('p', true)
  } finally {
    globalThis.fetch = real
  }
  assert.deepEqual(sent, [{ handoff: false, chat_id: 'abcdef' }, { handoff: true }])
})

test('a history read names the chat on screen', async () => {
  const urls: string[] = []
  const real = globalThis.fetch
  globalThis.fetch = (async (url: unknown) => {
    urls.push(String(url))
    return new Response(JSON.stringify({ messages: [] }))
  }) as typeof fetch
  try {
    await api.sessionHistory('p', undefined, undefined, undefined, undefined, 'abcdef')
    await api.sessionHistory('p')
  } finally {
    globalThis.fetch = real
  }
  assert.deepEqual(urls, ['/api/projects/p/session-history?chat_id=abcdef', '/api/projects/p/session-history'])
})
