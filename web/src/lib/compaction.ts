/** spec-102 §4.2 / §7.4: compaction as the feed and the run bar see it — the three engine events,
 *  a reducer for "is one running", and the rows of the feed. Pure, and no timers on purpose: a
 *  compaction takes anything from seconds to many minutes, so only an event may end it. */
import { t } from '../i18n'
import { fill, formatTokens } from './contextMeter'

export type CompactTrigger = 'auto' | 'manual' | 'early'

export interface CompactStartEvent {
  type: 'compact_start'
  trigger: CompactTrigger
  pre_tokens: number | null
  /** Epoch SECONDS, the server's clock. */
  started_at: number
  seq?: number
}

export interface CompactEvent {
  type: 'compact'
  trigger: CompactTrigger
  pre_tokens: number | null
  post_tokens: number | null
  post_approx: boolean
  duration_ms: number | null
  /** Equals the `uuid` of the same row in history. */
  item_id: string | null
  seq?: number
}

export interface CompactFailedEvent {
  type: 'compact_failed'
  trigger: CompactTrigger
  error: string | null
  cancelled: boolean
  seq?: number
}

/** What one feed row about a compaction needs (`ChatMessage.compaction`). */
export interface CompactionInfo {
  trigger: CompactTrigger | null
  pre: number | null
  post: number | null
  /** `post` is an estimate. */
  approx: boolean
  ms: number | null
  itemId: string | null
  /** It did not complete (stopped ones included); nothing changed. */
  failed: boolean
  /** It did not complete because it was stopped. */
  cancelled: boolean
  error: string | null
}

export interface ActiveCompaction {
  trigger: CompactTrigger | null
  preTokens: number | null
  /** Epoch MILLISECONDS. */
  startedAt: number | null
}

/** One per chat. `seq` is this reducer's own cursor: the bus and the direct stream deliver the same
 *  events in any order, and an older one must never override a newer one. */
export interface CompactionState {
  active: ActiveCompaction | null
  seq: number
}

export const IDLE_COMPACTION: CompactionState = { active: null, seq: -1 }

type Raw = Record<string, unknown>

const num = (v: unknown): number | null =>
  typeof v === 'number' && Number.isFinite(v) && v >= 0 ? v : null
const str = (v: unknown): string | null => (typeof v === 'string' && v ? v : null)
const trigger = (v: unknown): CompactTrigger | null =>
  v === 'auto' || v === 'manual' || v === 'early' ? v : null

/** Feed it anything from the bus, the direct stream or `/live`; what is not about compaction
 *  returns the same state object. Two actions are the caller's own:
 *  `{type:'reset'}` — another chat, another session, rotate, forget, runtime switch (cursor too);
 *  `{type:'idle'}`  — Stop, or a poll that found the chat idle (the cursor stays). */
export function reduceCompaction(state: CompactionState, event: object): CompactionState {
  const e = event as Raw
  if (e.type === 'reset') return IDLE_COMPACTION
  if (e.type === 'idle') return state.active ? { ...state, active: null } : state

  const started = e.type === 'compact_start'
  const ends = e.type === 'compact' || e.type === 'compact_failed'
    // Run lifecycle frames are keyed by `kind`.
    || e.kind === 'run_start' || e.kind === 'run_end' || e.type === 'run_start' || e.type === 'run_end'
  if (!started && !ends) return state

  const seq = typeof e.seq === 'number' ? e.seq : null
  if (seq != null && seq <= state.seq) return state
  const cursor = seq ?? state.seq

  if (started) {
    const at = num(e.started_at)
    return {
      seq: cursor,
      active: { trigger: trigger(e.trigger), preTokens: num(e.pre_tokens), startedAt: at == null ? null : at * 1000 },
    }
  }
  if (!state.active && cursor === state.seq) return state
  return { seq: cursor, active: null }
}

/** The state after a list of events: what a reload in the middle rebuilds from `/live`. */
export function replayCompaction(events: readonly object[]): CompactionState {
  return events.reduce<CompactionState>(reduceCompaction, IDLE_COMPACTION)
}

/** `Compacting context · 221K` — the run bar's label while one is running. */
export function compactingLabel(active: ActiveCompaction): string {
  return active.preTokens == null
    ? t['context.compacting']
    : fill(t['context.compacting_size'], { size: formatTokens(active.preTokens) })
}

/** Seconds since it started; `now` in epoch milliseconds. A device clock behind the server reads 0. */
export function compactionElapsedSec(active: ActiveCompaction, now: number): number | null {
  return active.startedAt == null ? null : Math.max(0, Math.floor((now - active.startedAt) / 1000))
}

/** The row of a finished compaction event; null for every other event. */
export function compactionFromEvent(event: object): CompactionInfo | null {
  const e = event as Raw
  if (e.type === 'compact') {
    return {
      trigger: trigger(e.trigger), pre: num(e.pre_tokens), post: num(e.post_tokens),
      approx: e.post_approx === true, ms: num(e.duration_ms), itemId: str(e.item_id),
      failed: false, cancelled: false, error: null,
    }
  }
  if (e.type === 'compact_failed') {
    return {
      trigger: trigger(e.trigger), pre: null, post: null, approx: false, ms: null, itemId: null,
      failed: true, cancelled: e.cancelled === true, error: str(e.error),
    }
  }
  return null
}

/** The row of a `compact` entry of session-history (§4.5). */
export function compactionFromHistory(row: {
  uuid?: string | null
  trigger?: string | null
  pre_tokens?: number | null
  post_tokens?: number | null
  post_approx?: boolean | null
  duration_ms?: number | null
}): CompactionInfo {
  return {
    trigger: trigger(row.trigger), pre: num(row.pre_tokens), post: num(row.post_tokens),
    approx: row.post_approx === true, ms: num(row.duration_ms), itemId: str(row.uuid),
    failed: false, cancelled: false, error: null,
  }
}

/** What `mergeCompactRows` reads of a feed row. */
export interface CompactFeedRow {
  id?: string
  role: string
  uuid?: string | null
  compaction?: CompactionInfo | null
}

/** A row history does not hold (yet). Shaped to sit in a `ChatMessage[]`. */
export interface LiveCompactRow {
  id: string
  role: 'compact'
  text: string
  tools: never[]
  streaming: false
  uuid?: string
  /** Epoch ms, when the start event of this compaction was seen too. */
  ts?: number
  compaction: CompactionInfo
}

function filled(row: CompactionInfo, live: CompactionInfo): CompactionInfo {
  return {
    ...row,
    trigger: row.trigger ?? live.trigger,
    pre: row.pre ?? live.pre,
    post: row.post ?? live.post,
    approx: row.post == null ? live.approx : row.approx,
    ms: row.ms ?? live.ms,
    itemId: row.itemId ?? live.itemId,
  }
}

/** `/compact` as the first word, with or without instructions after it: the same rule as the
 *  server's `context_meter.is_compact_command`. Such a prompt is a command, never a user row. */
export function isCompactCommand(text: unknown): boolean {
  return typeof text === 'string' && text.trim().split(/\s+/, 1)[0] === '/compact'
}

/** A compaction event of either stream or of `/live`. */
export function isCompactionEvent(event: object): boolean {
  const type = (event as Raw).type
  return type === 'compact_start' || type === 'compact' || type === 'compact_failed'
}

/** History rows plus what the live events of the last turn know (`/live`), on every hydrate:
 *  - a row is matched by `item_id` = `uuid`, and the sizes history could not tell are filled in;
 *  - a finished compaction history does not have yet is appended;
 *  - failed and stopped ones are in no history, so they are appended every time.
 *  Applying it to its own result changes nothing. The input is not modified. */
export function mergeCompactRows<T extends CompactFeedRow>(
  historyRows: readonly T[], liveEvents: readonly object[],
): (T | LiveCompactRow)[] {
  const rows: (T | LiveCompactRow)[] = [...historyRows]
  let startedAt: number | null = null
  liveEvents.forEach((event, index) => {
    const e = event as Raw
    if (e.type === 'compact_start') {
      const at = num(e.started_at)
      startedAt = at == null ? null : at * 1000
      return
    }
    const info = compactionFromEvent(event)
    if (!info) return
    const began = startedAt
    startedAt = null
    const id = info.itemId ? `compact:${info.itemId}` : `compact-live:${num(e.seq) ?? index}`
    const at = rows.findIndex(r => r.id === id || (r.role === 'compact' && info.itemId != null
      && (r.uuid === info.itemId || r.compaction?.itemId === info.itemId)))
    if (at >= 0) {
      const row = rows[at]
      const mine = row.compaction
      rows[at] = { ...row, compaction: mine ? filled(mine, info) : info }
      return
    }
    rows.push({
      id, role: 'compact', text: '', tools: [], streaming: false, compaction: info,
      ...(info.itemId ? { uuid: info.itemId } : {}),
      ...(began != null ? { ts: began + (info.ms ?? 0) } : {}),
    })
  })
  return rows
}

/** What `placeCompactRow` reads of the row an answer is streaming into. */
export interface AnswerRow extends CompactFeedRow {
  streaming?: boolean
  text?: string
  tools?: readonly unknown[]
  error?: string | null
}

/** One live `compact` / `compact_failed` event drawn into the feed, keeping its place in the turn
 *  and the open answer row LAST (an engine error that follows has to land on it):
 *  - the row is already there (history, the other stream): filled in place;
 *  - the open answer is still empty: the row goes above it;
 *  - the open answer has content: it is closed and `reopen` makes a new empty one below the row.
 *  Ids are `mergeCompactRows`'s own, so a later merge never doubles a row. */
export function placeCompactRow<T extends AnswerRow>(
  rows: readonly T[], event: object,
  opts: { reopen: (closed: T) => T; start?: object | null; now?: number },
): (T | LiveCompactRow)[] {
  const merged = mergeCompactRows(rows, opts.start ? [opts.start, event] : [event])
  if (merged.length === rows.length) return merged
  const added = merged[merged.length - 1] as LiveCompactRow
  const row = added.ts == null && opts.now != null ? { ...added, ts: opts.now } : added
  const last = rows[rows.length - 1]
  if (!last || last.role !== 'assistant' || !last.streaming) return [...rows, row]
  if (!last.text && !last.tools?.length && !last.error) return [...rows.slice(0, -1), row, last]
  return [...rows.slice(0, -1), { ...last, streaming: false }, row, opts.reopen(last)]
}

/** Is the answer starting at `index` the output of a `/compact` turn? "Forget from here" must not
 *  anchor there: it has no prompt of its own, so it would cut the turn before it. */
export function inCompactTurn(
  feed: readonly (CompactFeedRow & { compactTurn?: boolean })[], index: number,
): boolean {
  if (feed[index]?.compactTurn) return true
  for (let i = index - 1; i >= 0; i--) {
    const row = feed[i]
    if (row.role === 'user') return false
    // An automatic one sits inside an ordinary turn; a commanded one starts its own.
    const how = row.role === 'compact' ? row.compaction?.trigger : null
    if (how === 'manual' || how === 'early') return true
  }
  return false
}

const HOW = {
  auto: 'timeline.compacted_auto', manual: 'timeline.compacted_manual', early: 'timeline.compacted_early',
} as const

/** The timeline's line for a `session_compacted` row. `engine` is the display name. */
export function timelineCompactionText(
  row: { trigger?: string | null; pre_tokens?: number | null; post_tokens?: number | null },
  engine: string,
): string {
  const size = (v: unknown) => { const n = num(v); return n ? formatTokens(n) : '—' }
  return fill(t['timeline.event_compacted'], {
    how: t[HOW[trigger(row.trigger) ?? 'auto']],
    pre: size(row.pre_tokens), post: size(row.post_tokens), engine,
  })
}
