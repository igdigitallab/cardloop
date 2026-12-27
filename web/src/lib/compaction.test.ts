// The compaction reducer and the feed rows (spec-102 §7.4, acceptance A5 and A13).
//
//   cd web
//   npx esbuild src/lib/compaction.test.ts --bundle --platform=node --format=cjs \
//     --outfile=/tmp/compaction/compaction.test.cjs --log-level=warning
//   node --test /tmp/compaction/
import { test, mock } from 'node:test'
import assert from 'node:assert/strict'
import {
  compactingLabel, compactionElapsedSec, compactionFromEvent, compactionFromHistory, IDLE_COMPACTION,
  mergeCompactRows, reduceCompaction, replayCompaction, type CompactFeedRow, type CompactionState,
} from './compaction'

const STARTED = 1_800_000_000   // epoch seconds
const start = (seq?: number) =>
  ({ type: 'compact_start', trigger: 'manual', pre_tokens: 221_000, started_at: STARTED, seq })
const done = (seq?: number, over: object = {}) => ({
  type: 'compact', trigger: 'manual', pre_tokens: 245_000, post_tokens: 24_000, post_approx: false,
  duration_ms: 94_000, item_id: 'item-1', seq, ...over,
})
const failed = (seq?: number, cancelled = false) =>
  ({ type: 'compact_failed', trigger: 'manual', error: cancelled ? null : 'stream broke', cancelled, seq })
const run = (s: CompactionState, ...events: object[]) => events.reduce<CompactionState>(reduceCompaction, s)

test('start, then each way of ending', () => {
  const active = run(IDLE_COMPACTION, start(1))
  assert.deepEqual(active.active, { trigger: 'manual', preTokens: 221_000, startedAt: STARTED * 1000 })
  assert.equal(compactingLabel(active.active!), 'Compacting context · 221K')
  for (const end of [done(2), failed(2), failed(2, true), { kind: 'run_end', seq: 2 },
    { kind: 'run_start', seq: 2 }, { type: 'idle' }, { type: 'reset' }]) {
    assert.equal(run(active, end).active, null, JSON.stringify(end))
  }
})

test('an older event never overrides a newer one (two streams, any order)', () => {
  const finished = run(IDLE_COMPACTION, start(5), done(9))
  assert.equal(run(finished, start(5)), finished)        // duplicate start cannot revive it
  assert.equal(run(finished, done(9)), finished)
  // The end arrived first on one stream: the late start is ignored.
  assert.equal(run(IDLE_COMPACTION, done(9), start(5)).active, null)
  // The run_start of this turn arriving late on the bus does not end its compaction.
  const s = run(IDLE_COMPACTION, start(11))
  assert.equal(run(s, { kind: 'run_start', seq: 10 }), s)
  // A run_end with nothing running still moves the cursor past a late start.
  assert.equal(run(IDLE_COMPACTION, { kind: 'run_end', seq: 20 }, start(15)).active, null)
})

test('idle keeps the cursor, reset drops it (another chat counts from its own seq)', () => {
  const idle = run(IDLE_COMPACTION, start(40), { type: 'idle' })
  assert.equal(run(idle, start(40)).active, null)
  const reset = run(idle, { type: 'reset' })
  assert.deepEqual(reset, IDLE_COMPACTION)
  assert.ok(run(reset, start(3)).active)
})

test('events that are not about compaction leave the state object alone', () => {
  const s = run(IDLE_COMPACTION, start(1))
  for (const e of [{ type: 'text', seq: 2 }, { type: 'tool', kind: 'bash', seq: 3 }, { type: 'context', seq: 4 },
    { kind: 'compact', trigger: 'auto' }, { type: 'result', seq: 5 }, {}]) {
    assert.equal(run(s, e), s, JSON.stringify(e))
  }
  assert.equal(run(IDLE_COMPACTION, { type: 'idle' }), IDLE_COMPACTION)
  assert.equal(run(IDLE_COMPACTION, { kind: 'run_end' }), IDLE_COMPACTION)
})

test('A13: a reload in the middle rebuilds it from /live, with the real start time', () => {
  const buffer = [{ kind: 'run_start', seq: 0 }, { type: 'text', seq: 1 }, start(2), { type: 'context', seq: 3 }]
  const s = replayCompaction(buffer)
  assert.ok(s.active)
  assert.equal(compactionElapsedSec(s.active!, (STARTED + 75) * 1000), 75)
  assert.equal(compactionElapsedSec(s.active!, (STARTED - 5) * 1000), 0)   // device clock behind
  assert.equal(replayCompaction([...buffer, done(4)]).active, null)
})

test('A5: only an event ends it — the reducer arms no timer', () => {
  const armed = [mock.method(globalThis, 'setTimeout'), mock.method(globalThis, 'setInterval')]
  try {
    const s = run(IDLE_COMPACTION, start(1), { type: 'text', seq: 2 })
    assert.equal(armed.reduce((n, m) => n + m.mock.callCount(), 0), 0)
    assert.equal(compactionElapsedSec(s.active!, (STARTED + 263) * 1000), 263)   // a real long one
    assert.ok(s.active)
  } finally {
    mock.restoreAll()
  }
})

test('the row of an event', () => {
  assert.deepEqual(compactionFromEvent(done(1)), {
    trigger: 'manual', pre: 245_000, post: 24_000, approx: false, ms: 94_000, itemId: 'item-1',
    failed: false, cancelled: false, error: null,
  })
  assert.equal(compactionFromEvent(failed(1))!.error, 'stream broke')
  assert.equal(compactionFromEvent(failed(1))!.failed, true)
  assert.equal(compactionFromEvent(failed(1, true))!.cancelled, true)
  assert.equal(compactionFromEvent(start(1)), null)
  assert.equal(compactionFromEvent({ kind: 'compact' }), null)
})

const msg = (id: string, role: string, extra: Partial<CompactFeedRow> = {}): CompactFeedRow => ({ id, role, ...extra })
const historyRow = (over: Partial<CompactFeedRow> = {}) => msg('m2', 'compact', {
  uuid: 'item-1',
  compaction: compactionFromHistory({ uuid: 'item-1', trigger: null, pre_tokens: 245_000, post_tokens: null, duration_ms: null }),
  ...over,
})

test('merge: history row matched by item_id = uuid, only its unknown values filled', () => {
  const rows = [msg('m1', 'user'), historyRow()]
  const out = mergeCompactRows(rows, [start(1), done(2, { pre_tokens: 999, post_approx: true })])
  assert.equal(out.length, 2)
  assert.equal(out[0], rows[0])
  assert.deepEqual(out[1].compaction, {
    trigger: 'manual', pre: 245_000, post: 24_000, approx: true, ms: 94_000, itemId: 'item-1',
    failed: false, cancelled: false, error: null,
  })
  assert.equal(rows[1].compaction!.post, null)   // input untouched
})

test('merge: an estimate flag of a size history already has is not overwritten', () => {
  const rows = [historyRow({ compaction: compactionFromHistory({ uuid: 'item-1', post_tokens: 30_000, post_approx: true }) })]
  const [row] = mergeCompactRows(rows, [done(2)])
  assert.equal(row.compaction!.post, 30_000)
  assert.equal(row.compaction!.approx, true)
})

test('merge: unmatched and failed rows are appended, and applying it again changes nothing', () => {
  const events = [start(1), done(2, { item_id: 'item-2' }), start(3), failed(4), start(5), failed(6, true)]
  const once = mergeCompactRows([msg('m1', 'user'), historyRow()], events)
  assert.deepEqual(once.map(r => r.id), ['m1', 'm2', 'compact:item-2', 'compact-live:4', 'compact-live:6'])
  const appended = once[2] as { ts?: number; uuid?: string; streaming?: boolean }
  assert.equal(appended.ts, STARTED * 1000 + 94_000)
  assert.equal(appended.uuid, 'item-2')
  assert.equal(appended.streaming, false)
  assert.equal(once[3].compaction!.failed, true)
  assert.equal(once[4].compaction!.cancelled, true)
  assert.deepEqual(mergeCompactRows(once, events), once)
  assert.deepEqual(mergeCompactRows([], []), [])
})
