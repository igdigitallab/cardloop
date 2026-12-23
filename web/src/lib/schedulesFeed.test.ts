// The Schedules screen in feed mode (web/src/lib/schedulesFeed.ts): order, filters and the
// relative times. Run with `cd web && npm test`.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  filterRecords, filterScope, isHttpUrl, limitLevel, relativeTime, sortRecords,
  type FeedFilters, type FeedRecord,
} from './schedulesFeed'

function rec(id: string, over: Partial<FeedRecord> = {}): FeedRecord {
  return {
    id, title: id, project: null, host: null, kind: 'schedule', runner: null, enabled: true,
    when: null, next_run: null, last_run: null, status: 'ok', status_note: null, ai: [],
    manage_url: null, logs: null, ...over,
  }
}
const ids = (list: FeedRecord[]) => list.map(r => r.id)
const NONE: FeedFilters = { query: '', aiOnly: false, project: '', status: '', problemsOnly: false }
const ai = [{ does: 'sorts the mail', model: 'Haiku', via: 'subscription', calls_24h: 3, last_call: null }]

test('problems first, then by next run, events last', () => {
  const input = [
    rec('event', { kind: 'event' }),
    rec('off', { status: 'off' }),
    rec('nodate'),
    rec('later', { next_run: '2026-01-16T10:00:00Z' }),
    rec('broken-event', { kind: 'event', status: 'error' }),
    rec('soon', { next_run: '2026-01-15T10:00:00Z' }),
    rec('late', { status: 'late', next_run: '2026-01-17T10:00:00Z' }),
  ]
  assert.deepEqual(ids(sortRecords(input)),
    ['late', 'broken-event', 'soon', 'later', 'nodate', 'off', 'event'])
  assert.equal(input[0].id, 'event', 'the input is not reordered')
})

test('filters: AI only, project, status, problems', () => {
  const list = [
    rec('a', { ai, project: 'x', status: 'error' }),
    rec('b', { project: 'x', status: 'late' }),
    rec('c', { ai, project: 'y' }),
    rec('def-1', { deferred_id: 'def-1' }),
  ]
  assert.deepEqual(ids(filterRecords(list, NONE)), ['a', 'b', 'c', 'def-1'])
  assert.deepEqual(ids(filterRecords(list, { ...NONE, aiOnly: true })), ['a', 'c', 'def-1'])
  assert.deepEqual(ids(filterRecords(list, { ...NONE, project: 'x' })), ['a', 'b'])
  assert.deepEqual(ids(filterRecords(list, { ...NONE, status: 'ok' })), ['c', 'def-1'])
  assert.deepEqual(ids(filterRecords(list, { ...NONE, problemsOnly: true })), ['a', 'b'])
  // The problems count ignores the status pick but follows the other filters.
  assert.deepEqual(ids(filterScope(list, { ...NONE, aiOnly: true, status: 'ok' })), ['a', 'c', 'def-1'])
})

test('search covers titles, notes and AI entries in any language, all words required', () => {
  const list = [
    rec('a', { title: 'Überprüfung der Ausgaben', project: 'finance', ai }),
    rec('b', { status_note: 'Échec répété 14 fois' }),
  ]
  const find = (query: string) => ids(filterRecords(list, { ...NONE, query }))
  assert.deepEqual(find('ÜBERPRÜFUNG haiku'), ['a'])
  assert.deepEqual(find('sorts finance'), ['a'])
  assert.deepEqual(find('échec'), ['b'])
  assert.deepEqual(find('haiku nothing'), [])
})

test('relative time, both directions', () => {
  const now = Date.parse('2026-01-15T12:00:00Z')
  const at = (iso: string) => relativeTime(iso, now)
  assert.equal(at('2026-01-15T11:59:30Z'), 'just now')
  assert.equal(at('2026-01-15T11:55:00Z'), '5 min ago')
  assert.equal(at('2026-01-15T17:20:00Z'), 'in 5 h 20 min')
  assert.equal(at('2026-01-15T09:00:00Z'), '3 h ago')
  assert.equal(at('2026-01-17T16:00:00Z'), 'in 2 d 4 h')
  assert.equal(at('2025-12-16T12:00:00Z'), '30 d ago')
  assert.equal(relativeTime(null, now), null)
  assert.equal(relativeTime('not a date', now), null)
})

test('limit levels and link detection', () => {
  assert.deepEqual([null, 0, 70, 95].map(limitLevel), ['none', 'ok', 'warn', 'crit'])
  assert.equal(isHttpUrl('https://logs.example/x'), true)
  assert.equal(isHttpUrl('journalctl -u x'), false)
  assert.equal(isHttpUrl('javascript:alert(1)'), false)
})
