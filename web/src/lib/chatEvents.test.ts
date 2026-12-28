// Small rules of the chat's event handling (spec-102 review).
//
//   cd web && npm test
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { SSE_CATCH_UP_RUN_ID, addQueueItem, handoffCard, isDroppedCatchUp, isStillQueued, openQueuedTurn, queueAfterStop } from './chatEvents'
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

test('a bubble is queued only by an item of its own chat', () => {
  const items = [{ text: 'continue', chat_id: 'bbbbbb' }]
  assert.equal(isStillQueued({ text: 'continue' }, items, 'aaaaaa'), false)
  assert.equal(isStillQueued({ text: 'continue' }, items, 'bbbbbb'), true)
  // an item that names no chat, or a tab that does not know its own yet: the text decides
  assert.equal(isStillQueued({ text: 'continue' }, [{ text: 'continue' }], 'aaaaaa'), true)
  assert.equal(isStillQueued({ text: 'continue' }, items), true)
})

test('Stop drops the messages of its own chat and keeps the ones other chats wait with', () => {
  const items = [{ id: '1', chat_id: 'aaaaaa' }, { id: '2', chat_id: 'bbbbbb' }, { id: '3' }]
  const { dropped, kept } = queueAfterStop(items, 'aaaaaa')
  assert.deepEqual([dropped.map(i => i.id), kept.map(i => i.id)], [['1', '3'], ['2']])
  // before the chats are known nothing that names one is dropped
  assert.deepEqual(queueAfterStop(items, '').dropped.map(i => i.id), ['3'])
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

// ── A queued message's own bubble (matched by msg_id) ─────────────────────────

type Row = { id: string; role: string; text: string; msgId?: string; runId?: string; queued?: boolean; streaming?: boolean; tools: unknown[] }
const row = (id: string, role: string, text: string, over: Partial<Row> = {}): Row =>
  ({ id, role, text, tools: [], ...over })
const open = (rows: Row[], run: { msgId?: string; prompt?: string; runId?: string }, placeholder: string | null = null) =>
  openQueuedTurn(rows, { msgId: 'm2', prompt: 'second', runId: 'r2', ...run }, {
    ownPlaceholderId: placeholder,
    close: all => all.map(r => (r.streaming ? { ...r, streaming: false } : r)),
    answer: () => row('new', 'assistant', '', { streaming: true }),
  })
const shape = (rows: Row[] | null) => rows?.map(r => `${r.id}${r.queued ? ' queued' : ''}${r.streaming ? ' open' : ''}`)

test('a message queued mid-turn moves below the rest of that answer, above its own', () => {
  const rows = [row('u1', 'user', 'first'), row('a1', 'assistant', 'begin'),
    row('u2', 'user', 'second', { msgId: 'm2', queued: true }), row('a1b', 'assistant', 'rest', { streaming: true })]
  const out = open(rows, {})
  assert.deepEqual(shape(out), ['u1', 'a1', 'a1b', 'u2', 'new open'])
  assert.deepEqual([out![3].runId, out![4].runId], ['r2', 'r2'])
  // the same run announced again changes nothing
  assert.equal(open(out!, {}), out)
})

test('a bubble whose queued mark is already gone is still the same message', () => {
  const rows = [row('a1', 'assistant', 'done'), row('u2', 'user', 'second', { msgId: 'm2', queued: false })]
  assert.deepEqual(shape(open(rows, {})), ['a1', 'u2', 'new open'])
  // an edited queued message: the bubble takes what is really running
  assert.equal(open(rows, { prompt: 'edited' })![1].text, 'edited')
})

test('the pair of a direct send stays as it is, and only learns its run', () => {
  const rows = [row('u2', 'user', 'second', { msgId: 'm2' }), row('p', 'assistant', '', { streaming: true })]
  assert.deepEqual(shape(open(rows, {}, 'p')), ['u2', 'p open'])
  assert.deepEqual(shape(open(rows, {})), ['u2', 'p open'])
})

test('no id, or no such bubble: the caller keeps its text rules', () => {
  const rows = [row('u1', 'user', 'second', { queued: true })]
  assert.equal(open(rows, { msgId: undefined }), null)
  assert.equal(open(rows, { msgId: 'other' }), null)
})

test('the queued mark follows the message id, and the text only where there is none', () => {
  const items = [{ id: '1', msg_id: 'm1', text: 'same' }, { id: '2', text: 'bare' }]
  assert.equal(isStillQueued({ msgId: 'm1', text: 'edited since' }, items), true)
  assert.equal(isStillQueued({ msgId: 'm9', text: 'same' }, items), false)
  assert.equal(isStillQueued({ text: 'same' }, items), true)
  assert.equal(isStillQueued({ msgId: 'm9', text: 'bare' }, items), true)
})

test('the carried-over summary shows in the chat it was made for', () => {
  const live = { pending_handoff: 'SUMMARY', pending_handoff_chat_id: 'a' }
  assert.equal(handoffCard(live, 'a'), 'SUMMARY')
  assert.equal(handoffCard(live, 'b'), null)
  assert.equal(handoffCard(live, ''), 'SUMMARY')
  assert.equal(handoffCard({ pending_handoff: 'OLD' }, 'b'), 'OLD')
  assert.equal(handoffCard({}, 'b'), null)
})
