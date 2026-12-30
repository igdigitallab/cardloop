// The compaction reducer and the feed rows (spec-102 §7.4, acceptance A5 and A13).
//
//   cd web
//   npx esbuild src/lib/compaction.test.ts --bundle --platform=node --format=cjs \
//     --outfile=/tmp/compaction/compaction.test.cjs --log-level=warning
//   node --test /tmp/compaction/
import { test, mock } from 'node:test'
import assert from 'node:assert/strict'
import {
  compactingLabel, compactionElapsedSec, compactionFromEvent, compactionFromHistory, IDLE_COMPACTION, lastCompaction,
  inCompactTurn, isCompactCommand, isCompactionEvent, lastAnswerIndex, mergeCompactRows, placeCompactRow, windowStartTs, timelineCompactionText, reduceCompaction, replayCompaction, type CompactFeedRow, type CompactionState,
} from './compaction'

const STARTED = 1_800_000_000   // epoch seconds
test('last compact stays in its own session and skips a failed attempt', () => {
  const info = compactionFromHistory({ trigger: 'auto', pre_tokens: 220_000, post_tokens: 24_000 })
  const row = { role: 'compact', compaction: info }
  const failed = { role: 'compact', compaction: { ...info, failed: true } }
  const reset = { role: 'session_break' }
  assert.equal(lastCompaction([row, failed, { role: 'assistant' }]), info)
  assert.equal(lastCompaction([row, reset, failed]), null)
  assert.equal(lastCompaction([reset, row]), info)
})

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

test('what counts as a compact command', () => {
  for (const yes of ['/compact', '  /compact  ', '/compact keep the plan', '/compact\n\nattached file: a']) {
    assert.equal(isCompactCommand(yes), true, yes)
  }
  for (const no of ['/compacted', '/Compact', 'run /compact', '', '↺ /compact', null, undefined]) {
    assert.equal(isCompactCommand(no), false, String(no))
  }
  assert.equal(isCompactionEvent(start(1)), true)
  assert.equal(isCompactionEvent({ kind: 'compact' }), false)
  assert.equal(isCompactionEvent({ type: 'context' }), false)
})

type Row = { id: string; role: string; text: string; tools: unknown[]; streaming: boolean; ts?: number;
  compaction?: CompactFeedRow['compaction']; compactTurn?: boolean }
const row = (id: string, role: string, over: Partial<Row> = {}): Row =>
  ({ id, role, text: '', tools: [], streaming: false, ...over })
const place = (rows: Row[], event: object) => placeCompactRow(rows, event, {
  reopen: from => ({ ...from, id: 'reopened', text: '', tools: [], streaming: true }), now: 5_000,
}) as Row[]

test('a live row goes above an empty open answer, so an error still lands on it', () => {
  const rows = [row('u', 'user'), row('a', 'assistant', { streaming: true })]
  const out = place(rows, done(3))
  assert.deepEqual(out.map(r => r.id), ['u', 'compact:item-1', 'a'])
  assert.equal(out[1].ts, 5_000)
  assert.deepEqual(place(out, done(3)).map(r => r.id), ['u', 'compact:item-1', 'a'])   // the other stream
})

test('mid-turn: the answer so far is closed and a new one opens below the row', () => {
  const out = place([row('a', 'assistant', { streaming: true, text: 'working' })], failed(4))
  assert.deepEqual(out.map(r => [r.id, r.streaming]), [['a', false], ['compact-live:4', false], ['reopened', true]])
})

test('no open answer: the row is appended; history rows are matched, not doubled', () => {
  assert.deepEqual(place([row('a', 'assistant')], done(3)).map(r => r.id), ['a', 'compact:item-1'])
  const held = [row('hist-1', 'compact', { compaction: compactionFromHistory({ uuid: 'item-1' }) })]
  const out = place(held, done(3))
  assert.equal(out.length, 1)
  assert.equal(out[0].compaction?.post, 24_000)
  assert.equal(place(held, start(1)).length, 1)
})

test('"Forget from here" never anchors on the output of a compaction turn', () => {
  const commanded = row('c', 'compact', { compaction: compactionFromEvent(done(1)) })
  const auto = row('c', 'compact', { compaction: compactionFromEvent(done(1, { trigger: 'auto' })) })
  const u = row('u', 'user')
  const a = row('a', 'assistant')
  assert.equal(inCompactTurn([u, a, commanded, row('n', 'assistant')], 3), true)
  assert.equal(inCompactTurn([u, row('p', 'assistant', { compactTurn: true })], 1), true)
  assert.equal(inCompactTurn([u, a], 1), false)
  assert.equal(inCompactTurn([u, a, auto, row('n', 'assistant')], 3), false)
  assert.equal(inCompactTurn([u, a, commanded, row('u2', 'user'), row('n', 'assistant')], 4), false)
})

test('the timeline line: how, both sizes, the engine; unknown sizes are dashes', () => {
  assert.equal(timelineCompactionText({ trigger: 'manual', pre_tokens: 245_000, post_tokens: 24_000 }, 'Codex'),
    'Context compacted by hand — 245K → 24K · Codex · same session')
  assert.equal(timelineCompactionText({ trigger: 'early', pre_tokens: null }, 'Grok'),
    'Context compacted early — — → — · Grok · same session')
  assert.match(timelineCompactionText({}, 'Claude Code'), /^Context compacted automatically /)
})

// ── Where an unmatched row goes on a hydrate ──────────────────────────────────

const T = STARTED * 1000
const at = (id: string, ts: number, role = 'assistant') => ({ ...msg(id, role), ts })
/** A finished compaction that history does not have; it ended 94 s after STARTED. */
const unmatched = [start(1), done(2, { item_id: null })]
const ids = (rows: readonly { id?: string }[]) => rows.map(r => r.id)

test('merge: a row older than the loaded window is dropped, not appended under the last answer', () => {
  const rows = [at('m101', T + 500_000), at('m102', T + 600_000)]
  assert.deepEqual(ids(mergeCompactRows(rows, unmatched)), ['m101', 'm102'])
})

test('merge: a row with a known time goes where it happened, and stays there', () => {
  const rows = [at('m1', T - 10_000, 'user'), at('m2', T + 50_000), at('m3', T + 200_000, 'user')]
  const once = mergeCompactRows(rows, unmatched)
  assert.deepEqual(ids(once), ['m1', 'm2', 'compact-live:2', 'm3'])
  assert.deepEqual(mergeCompactRows(once, unmatched), once)
  // without its start event the time is unknown: at the end, as before
  assert.deepEqual(ids(mergeCompactRows(rows, [done(2, { item_id: null })])), ['m1', 'm2', 'm3', 'compact-live:2'])
})

test('merge: the buffer of another session of the same chat is not merged', () => {
  const rows = [at('m1', T - 10_000)]
  const events = [{ kind: 'run_start', source: 'chat' }, ...unmatched,
    { kind: 'run_end', source: 'chat', session_id: 'old-session' }]
  assert.deepEqual(ids(mergeCompactRows(rows, events, 'new-session')), ['m1'])
  assert.deepEqual(ids(mergeCompactRows(rows, events, 'old-session')), ['m1', 'compact-live:2'])
  assert.deepEqual(ids(mergeCompactRows(rows, events, null)), ['m1', 'compact-live:2'])
  // an ownerless background run that ended beside this turn does not name the buffer's session
  const beside = [{ kind: 'run_start', source: 'chat' }, ...unmatched,
    { kind: 'run_end', source: 'bg', session_id: 'someone-else' }]
  assert.deepEqual(ids(mergeCompactRows(rows, beside, 'new-session')), ['m1', 'compact-live:2'])
})

test('a running turn keeps its rows in place, but not one from above the window', () => {
  const rows: (Row & { ts?: number })[] = [
    { id: 'm101', role: 'assistant', ts: T + 500_000, text: 'earlier', tools: [], streaming: false },
    { id: 'a', role: 'assistant', text: 'so far', tools: [], streaming: true }]
  const opts = { reopen: (r: Row) => ({ ...r, id: 'b', text: '' }), start: start(1) }
  const older = placeCompactRow(rows, done(2, { item_id: null }), { ...opts, since: windowStartTs(rows) })
  assert.deepEqual(ids(older), ['m101', 'a'])
  const inTurn = placeCompactRow(rows, done(2, { item_id: null }), { ...opts, since: T })
  assert.deepEqual(ids(inTurn), ['m101', 'a', 'compact-live:2', 'b'])
})

test('the live option picker: an empty answer row does not take it from the last real one', () => {
  const a = (over: object = {}) => ({ role: 'assistant', text: '', tools: [] as unknown[], ...over })
  const real = a({ text: 'pick one' })
  assert.equal(lastAnswerIndex([real, { role: 'compact', text: '' }, a({ compactTurn: true })]), 0)
  assert.equal(lastAnswerIndex([real, a({ compactTurn: true, streaming: true })]), 0)
  assert.equal(lastAnswerIndex([real, a()]), 0)
  assert.equal(lastAnswerIndex([real, a({ tools: [{}] })]), 1)
  assert.equal(lastAnswerIndex([real, a({ error: 'boom' })]), 1)
  // the placeholder of an ordinary turn just sent: the question before it is answered
  assert.equal(lastAnswerIndex([real, { role: 'user', text: 'x' }, a({ streaming: true })]), 2)
  assert.equal(lastAnswerIndex([]), -1)
})

test('merge: Codex rows have no times, so a later compaction row does not date the window', () => {
  const rows = [msg('m1', 'user'), msg('m2', 'assistant'), { ...msg('c', 'compact'), uuid: 'later', ts: T + 900_000 }]
  const events = [start(1), failed(2)]
  assert.deepEqual(ids(mergeCompactRows(rows, events)), ['m1', 'm2', 'compact-live:2', 'c'])
  assert.equal(windowStartTs(rows), null)
})

test('merge: with no time to go by, a finished one a cut window lacks is on a page above', () => {
  const rows = [msg('m101', 'assistant', { idx: 101 }), msg('m102', 'assistant', { idx: 102 })]
  const ran = [start(1), done(2), { kind: 'run_end', source: 'chat' }]
  assert.deepEqual(ids(mergeCompactRows(rows, ran)), ['m101', 'm102'])
  // the window holds the session's start, or the turn still runs: history is just not there yet
  assert.equal(mergeCompactRows([msg('m1', 'assistant', { idx: 0 })], ran).length, 2)
  assert.equal(mergeCompactRows(rows, [start(1), done(2)]).length, 3)
  // a failed one is in no history at all
  assert.equal(mergeCompactRows(rows, [start(1), failed(2), { kind: 'run_end', source: 'chat' }]).length, 3)
})
