/** spec-102 §7.4: everything a chat knows about its context, and every way that knowledge ends.
 *  One pure reducer, so the reset list, the "which is newer" rules and the since-last-answer
 *  baseline are decided in one place (and tested without a browser). */
import { IDLE_COMPACTION, reduceCompaction, replayCompaction, type CompactionState } from './compaction'
import type { ContextReading } from './contextMeter'

export interface ChatContext {
  /** From `context` events and history responses only. */
  reading: ContextReading
  /** Cursor of the `context` events: a meter update never advances the feed's message cursor. */
  seq: number
  compaction: CompactionState
  /** Size when the current run started; null = nothing stored, or compacted since. */
  base: number | null
  /** A run is open: its baseline is not overwritten by a second announcement of the same run. */
  inRun: boolean
  /** Epoch ms of the last answer. */
  lastAnswerAt: number | null
  /** Prompt-cache TTL the engine reported, seconds. */
  cacheTtlSec: number | null
  /** Size at which the banner was dismissed. */
  dismissedAt: number | null
}

export const EMPTY_CHAT_CONTEXT: ChatContext = {
  reading: {}, seq: -1, compaction: IDLE_COMPACTION, base: null, inRun: false,
  lastAnswerAt: null, cacheTtlSec: null, dismissedAt: null,
}

/** What this module reads of a session-history response. */
export interface HistoryContext extends ContextReading {
  last_turn_at?: number | null
  last_cache_ttl_sec?: number | null
}

/** What it reads of `/live`. `ours` = the buffer belongs to the chat on screen. */
export interface LiveContextSnapshot {
  ours: boolean
  running: boolean
  cursor: number
  events: readonly object[]
}

export type ChatContextAction =
  /** Another chat or session, rotate, forget, runtime switch. */
  | { type: 'reset' }
  | { type: 'context'; event: object }
  /** A history response; with `live` it is a hydrate, which also rebuilds the compaction state. */
  | { type: 'history'; response: HistoryContext; live?: LiveContextSnapshot }
  /** Anything from either stream; only compaction events and run_start / run_end matter. */
  | { type: 'event'; event: object }
  | { type: 'run_started' }
  /** A `result` frame. Its context fields are deliberately not read. */
  | { type: 'answered'; at: number; ttlSec?: number | null }
  /** Stop, or a poll that found the chat idle (`cursor` = how far that poll had seen). */
  | { type: 'idle'; cursor?: number }
  | { type: 'dismiss' }

const FIELDS = [
  'context_tokens', 'context_window', 'context_compact_at', 'context_early_at', 'context_warn_at',
  'context_warn_red', 'context_warn_basis', 'context_fixed', 'context_approx',
] as const

/** Only the reading of an event or a response, so nothing else of it is kept. */
export function pickReading(source: object): ContextReading {
  const raw = source as Record<string, unknown>
  const out: Record<string, unknown> = {}
  for (const key of FIELDS) if (raw[key] !== undefined) out[key] = raw[key]
  return out as ContextReading
}

const size = (reading: ContextReading) =>
  typeof reading.context_tokens === 'number' && reading.context_tokens > 0 ? reading.context_tokens : null

/** Current size minus the size at the start of the run; null = no row to show. */
export function sinceLastAnswer(state: ChatContext): number | null {
  const now = size(state.reading)
  return state.base == null || now == null ? null : now - state.base
}

function withReading(state: ChatContext, event: object): ChatContext {
  const seq = (event as { seq?: unknown }).seq
  if (typeof seq === 'number') {
    if (seq <= state.seq) return state
    return { ...state, seq, reading: pickReading(event) }
  }
  return { ...state, reading: pickReading(event) }
}

function fromHistory(
  state: ChatContext, response: HistoryContext, snapshot: LiveContextSnapshot | undefined,
): ChatContext {
  // A real cursor is never negative (the server counts from its boot time): -1 is the caller's
  // stand-in for a /live that failed, which says nothing about what runs or what is newer.
  const live = snapshot && snapshot.cursor >= 0 ? snapshot : undefined
  let next = state
  const latest = live?.ours && live.running
    ? [...live.events].reverse().find(e => (e as { type?: unknown }).type === 'context')
    : undefined
  // A `context` event newer than the response was made must not be moved back by it.
  const stale = live ? state.seq > live.cursor : state.seq >= 0
  if (latest) next = withReading(next, latest)
  else if (!stale) next = { ...next, reading: pickReading(response) }

  // What the response covers has been applied: a replay of it must not move the meter back.
  if (live) next = { ...next, seq: Math.max(next.seq, live.cursor) }

  if (live && state.compaction.seq <= live.cursor) {
    const replayed = live.ours && live.running ? replayCompaction(live.events) : IDLE_COMPACTION
    next = { ...next, compaction: { active: replayed.active, seq: Math.max(replayed.seq, live.cursor) } }
  }
  const at = response.last_turn_at
  return {
    ...next,
    lastAnswerAt: at != null ? Math.max(at, next.lastAnswerAt ?? 0) : next.lastAnswerAt,
    cacheTtlSec: response.last_cache_ttl_sec ?? next.cacheTtlSec,
  }
}

function onEvent(state: ChatContext, event: object): ChatContext {
  const compaction = reduceCompaction(state.compaction, event)
  const e = event as { type?: unknown; kind?: unknown }
  const ended = e.kind === 'run_end' || e.type === 'run_end'
  if (compaction === state.compaction) return ended && state.inRun ? { ...state, inRun: false } : state
  // A finished one makes the baseline meaningless and the warning worth showing again.
  if (e.type === 'compact') return { ...state, compaction, base: null, dismissedAt: null }
  return ended ? { ...state, compaction, inRun: false } : { ...state, compaction }
}

export function chatContextReducer(state: ChatContext, action: ChatContextAction): ChatContext {
  switch (action.type) {
    case 'reset': return EMPTY_CHAT_CONTEXT
    case 'context': return withReading(state, action.event)
    case 'history': return fromHistory(state, action.response, action.live)
    case 'event': return onEvent(state, action.event)
    case 'run_started':
      return state.inRun ? state : { ...state, inRun: true, base: size(state.reading) }
    case 'answered':
      return {
        ...state, inRun: false, lastAnswerAt: action.at, cacheTtlSec: action.ttlSec ?? state.cacheTtlSec,
      }
    case 'idle': {
      const newer = action.cursor != null && action.cursor >= 0 && state.compaction.seq > action.cursor
      const compaction = newer ? state.compaction : reduceCompaction(state.compaction, { type: 'idle' })
      return compaction === state.compaction && !state.inRun ? state : { ...state, compaction, inRun: false }
    }
    case 'dismiss': return { ...state, dismissedAt: size(state.reading) }
  }
}

// ── The "Compact early" switch that used to live in the browser ────────────────

export function earlyCompactKey(projectId: string, chatId: string): string {
  return `cops.chat.autorotate.${projectId}:${chatId}`
}

/** Chats whose browser-local switch was on and whose record has no value yet: the caller sends
 *  each one PATCH and removes the key once the server holds the value. Every other leftover key
 *  is removed here — the record's own answer wins, and "off" is the default. */
export function earlyCompactToMigrate(
  projectId: string,
  chats: readonly { id: string; early_compact?: boolean | null }[],
  storage: Pick<Storage, 'getItem' | 'removeItem'>,
): string[] {
  const out: string[] = []
  for (const chat of chats) {
    const key = earlyCompactKey(projectId, chat.id)
    const flag = storage.getItem(key)
    if (flag == null) continue
    if (flag === '1' && chat.early_compact == null) out.push(chat.id)
    else storage.removeItem(key)
  }
  return out
}
