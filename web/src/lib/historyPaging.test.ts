// Scroll-back paging bookkeeping (lib/historyPaging.ts).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  beforeCodexReplay, breakReason, breakRow, continuesAfterReset, feedSwitched, historyId, historyToMessages, nextOlder, olderAfterHydrate, sinceFor,
  type PrevOf,
} from './historyPaging'
import type { ChatMessage, PrevSession } from '../types'

const m = (idx: number, sid = 'S'): ChatMessage =>
  ({ id: `hist-${sid}-${idx}`, role: 'user', text: `q${idx}`, tools: [], streaming: false, idx, sid })
const range = (a: number, b: number, sid = 'S') => Array.from({ length: b - a }, (_, i) => m(a + i, sid))
const prev = (session_id: string, extra: Partial<PrevSession> = {}): PrevSession => ({
  session_id, trigger: 'auto', at: 1_790_000_000, context_tokens: 752_000, carried: true,
  handoff: 'summary', label: null, available: true, ...extra,
})
const none: PrevOf = () => undefined
const links = (map: Record<string, PrevSession | null>): PrevOf => sid => map[sid ?? '']

test('steered inputs stay in their original Codex turn, even after repeated text and a reload', () => {
  const user = { role: 'user' as const, text: 'Review', tools: [] }
  const added = { ...user, text: 'Continue', steered: true }
  const note = { role: 'assistant' as const, text: 'Reading.', tools: [], note: true }
  const history = [user, note, added, added]
  const steer = { kind: 'steer', text: added.text }
  const events = [{ kind: 'run_start' }, { type: 'text', text: note.text }, steer, steer]
  assert.deepEqual(beforeCodexReplay(history, user.text, events), [user])
  assert.deepEqual(beforeCodexReplay(history, user.text, events.slice(0, -1)), [user])
  assert.deepEqual(beforeCodexReplay(history, user.text, events.slice(2)), [user, note])
  assert.equal(beforeCodexReplay([...history, { ...note, note: false }], user.text, events), null)
  assert.equal(beforeCodexReplay([...history, { ...added, steered: false }], user.text, events), null)
})

test('Codex replays live commentary and compactions only once, preserving a settled answer', () => {
  const user = { role: 'user' as const, text: 'Review', tools: [] }
  const note = { role: 'assistant' as const, text: 'Checking.', tools: [] }
  const compact = { role: 'compact' as const, uuid: 'c', text: '', tools: [] }
  const history = [user, { ...note, note: true }, compact, note]
  const text = { type: 'text', text: note.text }
  const events = [{ kind: 'run_start' }, text, { type: 'subagent' }, { type: 'compact', item_id: 'c' }, text]
  assert.deepEqual(beforeCodexReplay(history, 'Review', events), [user])
  assert.deepEqual(beforeCodexReplay(history, 'Review', events.slice(2)), history.slice(0, 2))
  assert.equal(beforeCodexReplay(history, 'Review', events.slice(0, -1)), null)
  const ahead = [...history.slice(0, -1), { ...note, note: true }]
  assert.deepEqual(beforeCodexReplay(ahead, 'Review', events.slice(0, -1)), [user])
  assert.deepEqual(beforeCodexReplay(ahead, 'Review', [{ type: 'subagent' }]), ahead)
  const settled = [...history.slice(0, -1), { ...note, note: false }]
  assert.equal(beforeCodexReplay(settled, 'Review', events), null)
  const later = [...history, { ...user, text: 'Next' }]
  assert.equal(beforeCodexReplay(later, 'Review', events), null)
})

test('the next page is fetched above the loaded pages, or above the window when none', () => {
  assert.deepEqual(nextOlder([], 'S', 200, none), { kind: 'page', sid: 'S', before: 200 })
  assert.deepEqual(nextOlder(range(100, 200), 'S', 200, none), { kind: 'page', sid: 'S', before: 100 })
})

test('at a first message with nothing before it, or with unknown positions, there is nothing more', () => {
  assert.equal(nextOlder(range(0, 100), 'S', 100, links({ S: null })), null)
  assert.equal(nextOlder(range(0, 100), 'S', 100, none), null)
  assert.equal(nextOlder([], 'S', 0, links({ S: null })), null)
  assert.equal(nextOlder([], 'S', null, links({ S: prev('P') })), null)
})

test('at a first message the feed crosses into the session before it', () => {
  const p = prev('P')
  assert.deepEqual(nextOlder(range(0, 100), 'S', 100, links({ S: p })), { kind: 'prev', from: 'S', prev: p })
  // The window itself starts at the first message (a short session), or the chat was just reset.
  assert.deepEqual(nextOlder([], 'S', 0, links({ S: p })), { kind: 'prev', from: 'S', prev: p })
  assert.deepEqual(nextOlder([], null, 0, links({ '': p })), { kind: 'prev', from: null, prev: p })
})

test('the previous session pages back from its own positions, then crosses again', () => {
  const p = prev('P'), q = prev('Q')
  const older = [...range(40, 140, 'P'), breakRow('S', p), ...range(0, 50)]
  assert.deepEqual(nextOlder(older, 'S', 50, links({ S: p })), { kind: 'page', sid: 'P', before: 40 })
  const atStart = [...range(0, 140, 'P'), breakRow('S', p), ...range(0, 50)]
  assert.deepEqual(nextOlder(atStart, 'S', 50, links({ S: p, P: q })), { kind: 'prev', from: 'P', prev: q })
  assert.equal(nextOlder(atStart, 'S', 50, links({ S: p, P: null })), null)
})

test('an empty previous session is crossed, an unreadable one ends the feed', () => {
  const q = prev('Q')
  assert.deepEqual(nextOlder([breakRow('S', prev('P'))], 'S', 0, links({ P: q })),
    { kind: 'prev', from: 'P', prev: q })
  assert.equal(nextOlder([breakRow('S', prev('P', { available: false }))], 'S', 0, links({ P: q })), null)
})

test('a link back into a session already shown does not loop', () => {
  const older = [...range(0, 10, 'P'), breakRow('S', prev('P')), ...range(0, 5)]
  assert.equal(nextOlder(older, 'S', 5, links({ P: prev('S') })), null)
})

test('a hydrate asks for the window right after the loaded pages of its own session', () => {
  assert.equal(sinceFor([]), undefined)
  assert.equal(sinceFor(range(100, 200)), 200)
  assert.equal(sinceFor([...range(0, 10, 'P'), breakRow('S', prev('P'))]), 0)
  assert.equal(sinceFor([...range(0, 10, 'P'), breakRow('S', prev('P')), ...range(0, 30)]), 30)
})

test('pages stay when the window continues right after them', () => {
  const older = range(100, 200)
  assert.equal(olderAfterHydrate(older, 200, true), older)
  const crossed = [...range(0, 10, 'P'), breakRow('S', prev('P'))]
  assert.equal(olderAfterHydrate(crossed, 0, true), crossed)
})

test('pages go when the session changed, positions are gone, or a gap opened', () => {
  const older = range(100, 200)
  assert.deepEqual(olderAfterHydrate(older, 200, false), [])
  assert.deepEqual(olderAfterHydrate(older, null, true), [])
  assert.deepEqual(olderAfterHydrate(older, 260, true), [])
  // The window no longer starts at the first message: the earlier session is not adjacent any more.
  assert.deepEqual(olderAfterHydrate([...range(0, 10, 'P'), breakRow('S', prev('P'))], 40, true), [])
})

test('an overlapping window keeps only the pages above it, and the sessions above those', () => {
  const kept = olderAfterHydrate(range(100, 200), 150, true)
  assert.deepEqual(kept.map(x => x.idx), range(100, 150).map(x => x.idx))
  const head = [...range(0, 10, 'P'), breakRow('S', prev('P'))]
  const k2 = olderAfterHydrate([...head, ...range(0, 100)], 60, true)
  assert.deepEqual(k2.map(x => x.id), [...head, ...range(0, 60)].map(x => x.id))
  assert.deepEqual(olderAfterHydrate([...head, ...range(0, 100)], 0, true).map(x => x.id), head.map(x => x.id))
})

test('the first turn after a reset keeps the session shown above it', () => {
  const older = [...range(0, 10, 'P'), breakRow(null, prev('P'))]
  assert.equal(continuesAfterReset(older, null, prev('P')), true)
  assert.equal(continuesAfterReset(older, null, prev('OTHER')), false)
  assert.equal(continuesAfterReset(older, 'S', prev('P')), false)
  assert.equal(continuesAfterReset(older, null, null), false)
  assert.equal(continuesAfterReset(range(0, 10), null, prev('P')), false)
})

test('a break row says what reset the context', () => {
  assert.equal(breakReason(prev('P')), 'Auto-rotation at 752K tokens')
  assert.equal(breakReason(prev('P', { trigger: 'manual' })), 'Session reset by hand')
  assert.equal(breakReason(prev('P', { trigger: 'new' })), 'New session started from the session menu')
  assert.equal(breakReason(prev('P', { trigger: null })), 'Context reset')
  const row = breakRow('S', prev('P'))
  assert.equal(row.role, 'session_break')
  assert.equal(row.ts, 1_790_000_000_000)
  assert.equal(row.sessionBreak?.next, 'S')
})

test('a Codex window keeps its own cursor across a switch and crosses into Claude', () => {
  const sid = historyId({ provider: 'codex', codex_thread_id: 'T', session_id: null, messages: [] })
  assert.equal(sid, 'T')
  const p = prev('S', { provider: 'claude', next_provider: 'codex', trigger: 'manual' })
  assert.equal(breakReason(p), 'Claude → Codex · Session reset by hand')
  assert.equal(breakReason({ ...p, trigger: 'switch' }), 'Claude → Codex')
  assert.deepEqual(nextOlder([], sid, 25, none), { kind: 'page', sid: 'T', before: 25 })
  assert.deepEqual(nextOlder(range(0, 25, 'T'), sid, 25, links({ T: p })),
    { kind: 'prev', from: 'T', prev: p })
  // A bad link to the current thread cannot duplicate its window.
  assert.equal(nextOlder([m(0, 'S'), breakRow(sid, p)], sid, 0, links({ S: prev('T') })), null)
  assert.equal(historyId({ provider: 'grok', grok_session_id: 'G', session_id: null, messages: [] }), 'G')
  assert.equal(historyId({ session_id: 'S', messages: [] }), 'S')
})

test('history rows: compaction data on the divider, a /compact prompt is not a row', () => {
  const rows = historyToMessages([
    { role: 'user', text: 'q', tools: [], idx: 0 },
    { role: 'assistant', text: 'a', tools: [], idx: 1 },
    { role: 'user', text: '/compact keep the plan', tools: [], idx: 2 },
    { role: 'compact', text: 'summary', tools: [], idx: 3, uuid: 'u1', trigger: 'manual',
      pre_tokens: 245_000, post_tokens: 24_000, post_approx: true, duration_ms: null },
    { role: 'assistant', text: 'Compaction canceled.', tools: [], idx: 4 },
    { role: 'user', text: 'next', tools: [], idx: 5 },
    { role: 'assistant', text: 'b', tools: [], idx: 6 },
  ])
  assert.deepEqual(rows.map(r => r.id), ['hist-0', 'hist-1', 'hist-3', 'hist-4', 'hist-5', 'hist-6'])
  assert.deepEqual(rows[2].compaction, {
    trigger: 'manual', pre: 245_000, post: 24_000, approx: true, ms: null, itemId: 'u1',
    failed: false, cancelled: false, error: null,
  })
  assert.equal(rows[3].compactTurn, true)
  assert.equal(rows[5].compactTurn, undefined)
  assert.equal(historyToMessages([{ role: 'user', text: 'x', tools: [] }], 'abcdefabcdefabc')[0].id,
    'hist-abcdefabcdef-0')
})

test('feed_id: only a change within the same session is a switch', () => {
  const before = { sid: 'S', feed: 'transcript' }
  assert.equal(feedSwitched(before, 'S', 'updates'), true)
  assert.equal(feedSwitched(before, 'S', 'transcript'), false)
  assert.equal(feedSwitched(before, 'T', 'updates'), false)
  assert.equal(feedSwitched(before, 'S', undefined), false)
  assert.equal(feedSwitched({ sid: null, feed: null }, null, 'updates'), false)
})
