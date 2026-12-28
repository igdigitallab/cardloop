// The context state of one chat (spec-102 §7.4): what feeds it, what is newer, and what ends it.
//
//   cd web && npm test
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  EMPTY_CHAT_CONTEXT, chatContextReducer, earlyCompactKey, earlyCompactToMigrate, pickReading,
  sinceLastAnswer, type ChatContext, type ChatContextAction,
} from './chatContext'

const run = (s: ChatContext, ...actions: ChatContextAction[]) => actions.reduce(chatContextReducer, s)
const ctx = (tokens: number, seq?: number): ChatContextAction =>
  ({ type: 'context', event: { type: 'context', context_tokens: tokens, context_window: 258_400, seq } })
const ev = (event: object): ChatContextAction => ({ type: 'event', event })
const start = (seq: number) => ({ type: 'compact_start', trigger: 'manual', pre_tokens: 200_000, started_at: 100, seq })
const done = (seq: number) => ({ type: 'compact', trigger: 'manual', pre_tokens: 200_000, post_tokens: 20_000, seq })
const history = (tokens: number, live?: object, extra: object = {}): ChatContextAction => ({
  type: 'history', response: { context_tokens: tokens, context_window: 258_400, ...extra },
  ...(live ? { live: { ours: true, running: false, cursor: -1, events: [], ...live } } : {}),
})

test('an older context event never moves the meter back; a reading carries nothing else', () => {
  const s = run(EMPTY_CHAT_CONTEXT, ctx(100_000, 5), ctx(90_000, 4))
  assert.equal(s.reading.context_tokens, 100_000)
  assert.equal(s.seq, 5)
  assert.deepEqual(pickReading({ type: 'context', seq: 1, context_tokens: 0, extra: 1 }), { context_tokens: 0 })
})

test('the history read after an answer keeps a context event newer than the response', () => {
  const live = run(EMPTY_CHAT_CONTEXT, ctx(150_000, 40))
  // The response was made at cursor 30, before that event.
  assert.equal(run(live, history(100_000, { cursor: 30 })).reading.context_tokens, 150_000)
  assert.equal(run(live, history(100_000, { cursor: 40 })).reading.context_tokens, 100_000)
  // /live failed (its fallback says cursor -1; a real cursor never is): nothing tells whether the
  // response is newer than that event, so the event stays.
  assert.equal(run(live, history(100_000, { cursor: -1 })).reading.context_tokens, 150_000)
  // With no event yet, history is all there is.
  assert.equal(run(EMPTY_CHAT_CONTEXT, history(100_000, { cursor: -1 })).reading.context_tokens, 100_000)
})

test('a failed /live ends no running compaction', () => {
  const s = run(EMPTY_CHAT_CONTEXT, ev(start(10)), history(1_000, { running: false, cursor: -1 }))
  assert.ok(s.compaction.active)
})

test('a hydrate moves the context cursor to what /live had seen: a replay cannot move the meter back', () => {
  const s = run(EMPTY_CHAT_CONTEXT, history(100_000, { cursor: 30 }))
  assert.equal(s.seq, 30)
  assert.equal(run(s, ctx(90_000, 29)).reading.context_tokens, 100_000)
  assert.equal(run(s, ctx(110_000, 31)).reading.context_tokens, 110_000)
  // ... and it never goes down
  assert.equal(run(run(s, ctx(120_000, 50)), history(100_000, { cursor: 40 })).seq, 50)
})

test('a running turn: its newest context event wins over the history response', () => {
  const events = [{ type: 'context', seq: 3, context_tokens: 70_000 }, { type: 'context', seq: 4, context_tokens: 80_000 }]
  const s = run(EMPTY_CHAT_CONTEXT, history(10_000, { running: true, cursor: 4, events }))
  assert.equal(s.reading.context_tokens, 80_000)
  // Another chat's buffer is not read at all.
  const other = run(EMPTY_CHAT_CONTEXT, history(10_000, { ours: false, running: true, cursor: 4, events }))
  assert.equal(other.reading.context_tokens, 10_000)
})

test('the compaction state is rebuilt from /live on every hydrate (reload in the middle)', () => {
  const s = run(EMPTY_CHAT_CONTEXT, history(10_000, { running: true, cursor: 8, events: [start(7)] }))
  assert.equal(s.compaction.active?.startedAt, 100_000)
  // The same buffer of a finished turn shows nothing as running, and the start cannot come back.
  const idle = run(s, history(10_000, { running: false, cursor: 9, events: [start(7)] }))
  assert.equal(idle.compaction.active, null)
  assert.equal(run(idle, ev(start(7))).compaction.active, null)
})

test('a /live response older than a live event does not undo it', () => {
  const s = run(EMPTY_CHAT_CONTEXT, ev(start(10)), ev(done(12)))
  const late = run(s, history(1_000, { running: true, cursor: 11, events: [start(10)] }))
  assert.equal(late.compaction.active, null)
})

test('idle: Stop always ends it; a poll only when it had seen as far as the start', () => {
  const s = run(EMPTY_CHAT_CONTEXT, ev(start(20)))
  assert.ok(run(s, { type: 'idle', cursor: 19 }).compaction.active)
  assert.equal(run(s, { type: 'idle', cursor: 20 }).compaction.active, null)
  assert.equal(run(s, { type: 'idle' }).compaction.active, null)
  assert.equal(run(s, ev({ kind: 'run_start', seq: 21 })).compaction.active, null)
  // Nothing to end: the same object, so React does not re-render.
  assert.equal(run(EMPTY_CHAT_CONTEXT, { type: 'idle' }), EMPTY_CHAT_CONTEXT)
})

test('since last answer: from the size at the start of the run', () => {
  const started = run(EMPTY_CHAT_CONTEXT, ctx(100_000, 1), { type: 'run_started' })
  // The second announcement of the same run (send, then the bus) keeps the first baseline.
  assert.equal(sinceLastAnswer(run(started, ctx(112_000, 2), { type: 'run_started' })), 12_000)
  const next = run(started, ctx(112_000, 2), { type: 'answered', at: 1 }, { type: 'run_started' })
  assert.equal(sinceLastAnswer(next), 0)
  // A run_end closes the run too (queued and background runs send no result frame here).
  const ended = run(started, ctx(112_000, 2), ev({ kind: 'run_end', seq: 3 }), { type: 'run_started' })
  assert.equal(sinceLastAnswer(ended), 0)
})

test('since last answer: nothing stored, or a compaction in between, is no row', () => {
  assert.equal(sinceLastAnswer(run(EMPTY_CHAT_CONTEXT, ctx(100_000, 1))), null)
  assert.equal(sinceLastAnswer(run(EMPTY_CHAT_CONTEXT, { type: 'run_started' }, ctx(100_000, 1))), null)
  const s = run(EMPTY_CHAT_CONTEXT, ctx(100_000, 1), { type: 'run_started' }, ev(done(2)), ctx(20_000, 3))
  assert.equal(sinceLastAnswer(s), null)
})

test('the reset list: reading, compaction, baseline, cache, last answer and the dismissal', () => {
  const full = run(EMPTY_CHAT_CONTEXT, ctx(100_000, 5), { type: 'run_started' }, ev(start(6)),
    { type: 'answered', at: 123, ttlSec: 3600 }, { type: 'dismiss' })
  for (const value of [full.base, full.lastAnswerAt, full.cacheTtlSec, full.dismissedAt, full.compaction.active]) {
    assert.notEqual(value, null)
  }
  assert.equal(run(full, { type: 'reset' }), EMPTY_CHAT_CONTEXT)
  // ... and another chat counts from its own seq.
  assert.equal(run(full, { type: 'reset' }, ctx(1_000, 2)).reading.context_tokens, 1_000)
})

test('the cache: a result without a TTL keeps the last known one; history supplies it after a reload', () => {
  const s = run(EMPTY_CHAT_CONTEXT, history(1, undefined, { last_turn_at: 500, last_cache_ttl_sec: 3600 }))
  assert.deepEqual([s.lastAnswerAt, s.cacheTtlSec], [500, 3600])
  const next = run(s, { type: 'answered', at: 900, ttlSec: null })
  assert.deepEqual([next.lastAnswerAt, next.cacheTtlSec], [900, 3600])
  // A history read that lags behind the answer does not move its time back.
  assert.equal(run(next, history(1, { cursor: -1 }, { last_turn_at: 500 })).lastAnswerAt, 900)
})

test('a re-read after a runtime switch applies the reading unless a new one has arrived', () => {
  const fresh = run(EMPTY_CHAT_CONTEXT, history(50_000))
  assert.equal(fresh.reading.context_tokens, 50_000)
  assert.equal(run(EMPTY_CHAT_CONTEXT, ctx(60_000, 9), history(50_000)).reading.context_tokens, 60_000)
})

test('a finished compaction lets the warning show again', () => {
  const s = run(EMPTY_CHAT_CONTEXT, ctx(100_000, 1), { type: 'dismiss' })
  assert.equal(s.dismissedAt, 100_000)
  assert.equal(run(s, ev(done(2))).dismissedAt, null)
  const failed = run(s, ev({ type: 'compact_failed', trigger: 'manual', seq: 2 }))
  assert.equal(failed.dismissedAt, 100_000)
})

test('the old browser flag moves to the chat record once, and only where it has no value', () => {
  const items = new Map([
    [earlyCompactKey('p', 'on'), '1'], [earlyCompactKey('p', 'off'), '0'],
    [earlyCompactKey('p', 'said-no'), '1'], [earlyCompactKey('p', 'has'), '1'],
    [earlyCompactKey('other', 'on'), '1'],
  ])
  const storage = { getItem: (k: string) => items.get(k) ?? null, removeItem: (k: string) => { items.delete(k) } }
  const chats = [{ id: 'on' }, { id: 'off' }, { id: 'said-no', early_compact: false },
    { id: 'has', early_compact: true }, { id: 'never' }]
  assert.deepEqual(earlyCompactToMigrate('p', chats, storage), ['on'])
  // The one to PATCH keeps its flag until the server holds the value; another project is untouched.
  assert.deepEqual([...items.keys()], [earlyCompactKey('p', 'on'), earlyCompactKey('other', 'on')])
  assert.equal(earlyCompactKey('p', 'on'), 'cops.chat.autorotate.p:on')
})
